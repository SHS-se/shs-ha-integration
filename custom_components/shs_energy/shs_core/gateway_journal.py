"""Migration-bound gateway sessions and durable, arrival-ordered receipts.

This is a new database. Source command journals remain sealed evidence; none of
these methods can unseal one, run a controller, or dispatch a native service.
"""
from contextlib import closing
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import sqlite3
from time import perf_counter
from uuid import uuid4
import zlib

from .command_journal import WriterLease, encoded, now_ms, RoutedCommand, ObligationCommand
from .device_ownership import decode_ownership
from .device_port import compact_device_intent
from .car_readiness import observe_location
from datetime import datetime, timezone
from .grid_capacity import empty_capacity, canonicalize_capacity, prepare_capacity, finish_capacity, observe_capacity, dispatch_capacity, observe_power_peak, merge_power_peaks

PROTOCOL = 2
RECEIPT_KINDS = frozenset(('gap', 'session', 'configuration', 'observation', 'outcome', 'activation'))
PHYSICAL_RECORDS = frozenset({
    'ownership', 'battery_writer', 'physical', 'battery_obligation',
    'execution_configuration', 'entity_catalogue', 'source_admission',
    'house_import_limit', 'grid_capacity', 'power_peaks', 'heating_overrides',
    'run_progress', 'ev_charge_override', 'ev_readiness', 'vacation', 'notifications',
    'car_plug_reminder',
})
_LOGGER = logging.getLogger(__name__)
_PACKED_TABLES = {
    'commands': ("command_id TEXT PRIMARY KEY, digest TEXT NOT NULL, payload BLOB NOT NULL CHECK(typeof(payload)='blob'), session TEXT NOT NULL, status TEXT NOT NULL, prepared_at_ms INTEGER NOT NULL, finished_at_ms INTEGER, reason TEXT, route_id TEXT, step_index INTEGER", ('payload',)),
    'operations': ("id TEXT PRIMARY KEY, session TEXT NOT NULL, payload BLOB NOT NULL CHECK(typeof(payload)='blob'), result BLOB CHECK(result IS NULL OR typeof(result)='blob')", ('payload', 'result')),
    'routes': ("id TEXT PRIMARY KEY, session TEXT NOT NULL, payload BLOB NOT NULL CHECK(typeof(payload)='blob'), next_step INTEGER NOT NULL, status TEXT NOT NULL", ('payload',)),
}


class JournalStorageError(RuntimeError):
    """Invalid durable evidence must fault the stream, not reject one request."""


def _pack(text):
    return zlib.compress(text.encode('utf-8'), level=6)


def _unpack(blob):
    if type(blob) is not bytes:
        raise JournalStorageError('Gateway schema 3 requires compressed BLOB evidence')
    try:
        decoder = zlib.decompressobj()
        text = decoder.decompress(blob) + decoder.flush()
        if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise JournalStorageError('Incomplete or trailing compressed gateway evidence')
        return text.decode('utf-8')
    except (zlib.error, UnicodeError) as error:
        raise JournalStorageError('Corrupt compressed gateway evidence') from error


def _restored(blob):
    try:
        return json.loads(_unpack(blob))
    except ValueError as error:
        raise JournalStorageError('Invalid JSON in compressed gateway evidence') from error


class GatewayConflict(ValueError):
    """A request does not belong to the current durable gateway state."""


class GatewayRejected(ValueError):
    """A correlated request was rejected; the socket itself remains usable."""


class AdmissionPending(GatewayConflict, GatewayRejected):
    """HA refuses device work until the app holds its current settings and policy.

    A settings change does this briefly by design; the refused work is retried
    under the new context and is never equipment evidence.
    """


class ConfigurationPending(AdmissionPending):
    """Execution must be reevaluated against the newly installed configuration."""


def critical_gateway_error(error):
    """Integrity and lost session authority cannot be repaired as one device refusal."""
    return (isinstance(error, (JournalStorageError, sqlite3.DatabaseError))
            or isinstance(error, GatewayConflict) and not isinstance(error, AdmissionPending))


def digest(value):
    return sha256(encoded(value).encode()).hexdigest()


def validate_identity(identity):
    if type(identity) is not dict or set(identity) != {'entry_id', 'migration_id', 'export_sha256', 'pair'}:
        raise ValueError('Exact migration identity required')
    if any(type(identity[key]) is not str or not identity[key] for key in ('entry_id', 'migration_id', 'export_sha256')):
        raise ValueError('Invalid migration identity')
    pair = identity['pair']
    if (type(pair) is not dict or set(pair) != {'protocol', 'app_version', 'integration_version', 'core_sha256'}
            or type(pair['protocol']) is not int or pair['protocol'] != PROTOCOL
            or any(type(pair[key]) is not str or not pair[key] for key in ('app_version', 'integration_version', 'core_sha256'))):
        raise ValueError('Exact gateway protocol/release pair required')
    return json.loads(encoded(identity))


def cursor(value):
    if type(value) is not int or value < 0:
        raise ValueError('Receipt cursor must be a non-negative integer')
    return value


class GatewayJournal:
    def __init__(self, path):
        self.path = Path(path)
        self.lease = None
        self.boot = None

    def _connect(self, *, readonly=False):
        if self.path.is_symlink() or not self.path.is_file():
            raise ValueError('Gateway journal must be a regular file')
        db = sqlite3.connect(self.path.resolve(strict=True).as_uri() +
                             ('?mode=ro' if readonly else '?mode=rw'), uri=True)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=5000')
        if not readonly:
            db.execute('PRAGMA synchronous=FULL')
        if db.execute('PRAGMA user_version').fetchone()[0] not in (1,2,3):
            db.close()
            raise ValueError('Unsupported gateway journal')
        return db

    def connect(self, *, readonly=False):
        db = self._connect(readonly=readonly)
        try:
            db.execute('BEGIN' if readonly else 'BEGIN IMMEDIATE')
            return db
        except BaseException:
            db.close()
            raise

    @classmethod
    def seed(cls, path, identity, ownership, battery_writer, source_commands):
        """Called only with verified cold-export evidence under the source lease.

        source_commands is a read-only connection to the sealed source. Keep its
        payloads/outcomes as provenance; no imported row becomes a runnable command.
        """
        identity = validate_identity(identity)
        decode_ownership(ownership)
        if type(battery_writer) is not dict:
            raise ValueError('Invalid battery writer evidence')
        source = dict(source_commands.execute('SELECT * FROM authority WHERE id=1').fetchone())
        if source['owner'] != 'fenced' or source['migration_id'] != identity['migration_id'] or source['clean_stop'] != 1:
            raise ValueError('Gateway seed requires the sealed, cleanly stopped source')
        seed = dict(identity=identity, ownership=ownership, battery_writer=battery_writer, source_authority=source)
        # Hash the complete command sequence while streaming it; no in-memory ledger copy.
        command_hash = sha256()
        count = 0
        for row in source_commands.execute('SELECT * FROM commands ORDER BY ordinal'):
            command_hash.update(encoded(dict(row)).encode()+b'\n')
            count += 1
        seed.update(commands_sha256=command_hash.hexdigest(), command_count=count)
        path = Path(path)
        if path.is_symlink():
            raise ValueError('Gateway journal must be a regular file')
        if path.exists():
            with closing(cls(path).connect(readonly=True)) as db:
                previous = json.loads(db.execute('SELECT seed FROM authority').fetchone()[0])
                if previous != seed:
                    raise GatewayConflict('Gateway already belongs to different migration evidence')
            return cls(path)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        # A failed seed remains evidence and fails closed on retry, never replaced.
        with closing(sqlite3.connect(path)) as db:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE authority (id INTEGER PRIMARY KEY CHECK(id=1), seed TEXT NOT NULL, boot TEXT, session TEXT, generation INTEGER NOT NULL, configuration_revision INTEGER NOT NULL, activation TEXT)')
            db.execute('CREATE TABLE sessions (id TEXT PRIMARY KEY, instance TEXT NOT NULL, generation INTEGER NOT NULL, status TEXT NOT NULL, delivered INTEGER NOT NULL, offered INTEGER NOT NULL)')
            db.execute('CREATE TABLE receipts (ordinal INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL)')
            db.execute('CREATE TABLE latest (entity TEXT PRIMARY KEY, receipt INTEGER NOT NULL, payload TEXT NOT NULL)')
            db.execute('CREATE TABLE configuration (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, payload TEXT NOT NULL)')
            db.execute('CREATE TABLE activations (id TEXT PRIMARY KEY, proof TEXT NOT NULL, receipt INTEGER NOT NULL)')
            db.execute('CREATE TABLE inherited_commands (ordinal INTEGER PRIMARY KEY, command_id TEXT UNIQUE NOT NULL, source_status TEXT NOT NULL, status TEXT NOT NULL, evidence TEXT NOT NULL)')
            db.execute('CREATE TABLE ownership (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)')
            db.execute('CREATE TABLE records (name TEXT PRIMARY KEY, payload TEXT NOT NULL)')
            db.execute('CREATE TABLE commands (command_id TEXT PRIMARY KEY, digest TEXT NOT NULL, payload TEXT NOT NULL, session TEXT NOT NULL, status TEXT NOT NULL, prepared_at_ms INTEGER NOT NULL, finished_at_ms INTEGER, reason TEXT, route_id TEXT, step_index INTEGER)')
            db.execute('CREATE TABLE operations (id TEXT PRIMARY KEY, session TEXT NOT NULL, payload TEXT NOT NULL, result TEXT)')
            db.execute('CREATE TABLE routes (id TEXT PRIMARY KEY, session TEXT NOT NULL, payload TEXT NOT NULL, next_step INTEGER NOT NULL, status TEXT NOT NULL)')
            db.execute('INSERT INTO records VALUES (?,?)', ('battery_writer', encoded(battery_writer)))
            db.execute('INSERT INTO authority VALUES (1,?,NULL,NULL,0,0,NULL)', (encoded(seed),))
            db.execute('INSERT INTO ownership VALUES (1,?)', (encoded(ownership),))
            for row in source_commands.execute('SELECT * FROM commands ORDER BY ordinal'):
                row = dict(row)
                db.execute('INSERT INTO inherited_commands VALUES (?,?,?,?,?)', (
                    row['ordinal'], row['command_id'], row['status'],
                    'uncertain' if row['status'] == 'prepared' else row['status'], encoded(row)))
            db.execute('PRAGMA user_version=1')
            db.commit()
        # SQLite's commit fsyncs the database; persist the new directory entry too.
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return cls(path)

    @staticmethod
    def _append(db, kind, value):
        if kind not in RECEIPT_KINDS:
            raise ValueError('Unknown gateway receipt kind')
        ordinal = db.execute('SELECT high+1 FROM transport').fetchone()[0]
        db.execute('INSERT INTO receipts VALUES (?,?,?)',(ordinal,kind,encoded(value)))
        db.execute('UPDATE transport SET high=? WHERE id=1',(ordinal,))
        return ordinal

    def open(self):
        if self.lease is not None:
            raise RuntimeError('Gateway already open')
        lease = WriterLease(str(self.path)+'.lock')
        try:
            # Diagnostic readers in the app share this local database. In
            # rollback mode a long census blocks COMMIT and faults the stream.
            # WAL keeps readers on their snapshot while FULL sync preserves
            # durability. Select it under the writer lease, before BEGIN.
            with closing(self._connect()) as db:
                if db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
                    raise GatewayConflict('Gateway journal requires WAL mode')
                self._upgrade_storage(db)
                self._reclaim_storage(db)
            with closing(self.connect()) as db, db:
                old = db.execute('SELECT boot,session FROM authority').fetchone()
                self.boot = uuid4().hex
                db.execute("UPDATE sessions SET status='revoked' WHERE status='connected'")
                db.execute('UPDATE authority SET boot=?,session=NULL', (self.boot,))
                capacity = self._capacity(db)
                intents = capacity.get('coordination', {}).get('intents', {})
                for device, intent in intents.items():
                    intents[device] = compact_device_intent(intent)
                for command in db.execute("SELECT command_id,route_id FROM commands WHERE status='prepared'").fetchall():
                    finish_capacity(capacity, command['command_id'], 'uncertain')
                    db.execute("UPDATE commands SET status='uncertain',finished_at_ms=?,reason='gateway_interrupted' WHERE command_id=?", (now_ms(), command[0]))
                    if command['route_id']:
                        db.execute("UPDATE routes SET status='uncertain' WHERE id=?", (command['route_id'],))
                    self._append(db, 'outcome', {'command_id': command[0], 'status': 'uncertain', 'reason': 'gateway_interrupted'})
                self._save_capacity(db, capacity)
                self._append(db, 'gap', {'reason': 'gateway_restart' if old['boot'] else 'migration_cutover', 'previous_session': old['session'], 'boot': self.boot})
            self.lease = lease
            return self
        except BaseException:
            lease.close()
            self.boot = None
            raise

    @staticmethod
    def _upgrade_storage(db):
        """One atomic forward migration; exact text and scalar evidence survive."""
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if version == 3:
            return
        db.execute('BEGIN IMMEDIATE')
        with db:
            if version == 1:
                db.execute('CREATE TABLE transport (id INTEGER PRIMARY KEY CHECK(id=1), floor INTEGER NOT NULL, high INTEGER NOT NULL)')
                db.execute('INSERT INTO transport SELECT 1,0,coalesce(max(ordinal),0) FROM receipts')
            for table, (definition, packed) in _PACKED_TABLES.items():
                db.execute('CREATE TABLE '+table+'_packed ('+definition+')')
                rows = db.execute('SELECT * FROM '+table)
                columns = [column[0] for column in rows.description]
                positions = [columns.index(column) for column in packed]
                count = 0
                while batch := rows.fetchmany(256):
                    converted = []
                    for row in batch:
                        values = list(row)
                        for index in positions:
                            if values[index] is not None:
                                blob = _pack(values[index])
                                if _unpack(blob) != values[index]:
                                    raise JournalStorageError('Gateway migration changed evidence')
                                values[index] = blob
                        converted.append(values)
                    db.executemany('INSERT INTO '+table+'_packed VALUES ('+','.join('?' for _ in columns)+')', converted)
                    count += len(batch)
                if db.execute('SELECT count(*) FROM '+table+'_packed').fetchone()[0] != count:
                    raise JournalStorageError('Gateway migration lost evidence')
                db.execute('DROP TABLE '+table)
                db.execute('ALTER TABLE '+table+'_packed RENAME TO '+table)
            db.execute('CREATE TABLE storage_maintenance (id INTEGER PRIMARY KEY CHECK(id=1), reclaim_pending INTEGER NOT NULL CHECK(reclaim_pending IN (0,1)))')
            db.execute('INSERT INTO storage_maintenance VALUES (1,1)')
            db.execute('PRAGMA user_version=3')

    def _reclaim_storage(self, db):
        # The marker commits with the migration. A crash during VACUUM or its
        # checkpoint resumes this step; ordinary restarts do not rewrite the DB.
        if not db.execute('SELECT reclaim_pending FROM storage_maintenance WHERE id=1').fetchone()[0]:
            return
        before, started = self.path.stat().st_size, perf_counter()
        db.execute('VACUUM')
        busy, _, _ = db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        if busy:
            raise JournalStorageError('Gateway storage reclamation checkpoint blocked by a reader')
        with db:
            db.execute('UPDATE storage_maintenance SET reclaim_pending=0 WHERE id=1')
        _LOGGER.info('Gateway evidence compressed losslessly: %.1f -> %.1f MiB in %.1fs; all records retained',
                     before/1048576, self.path.stat().st_size/1048576, perf_counter()-started)

    def close(self):
        if self.lease:
            try:
                with closing(self.connect()) as db, db:
                    db.execute("UPDATE sessions SET status='revoked' WHERE status='connected'")
                    db.execute('UPDATE authority SET session=NULL WHERE boot=?', (self.boot,))
            finally:
                self.lease.close()
                self.lease = None
                self.boot = None

    def _owner(self, db):
        if not self.lease:
            raise GatewayConflict('Gateway is not running')
        self.lease.require_held()
        row = db.execute('SELECT * FROM authority').fetchone()
        if row['boot'] != self.boot:
            raise GatewayConflict('Gateway incarnation changed')
        return row

    def _session(self, db, session):
        row = self._owner(db)
        current = db.execute('SELECT * FROM sessions WHERE id=?', (session,)).fetchone()
        if row['session'] != session or current is None or current['status'] != 'connected':
            raise GatewayConflict('Session is revoked; reconnect and reconcile')
        return row, current

    def begin(self, identity, instance):
        if type(instance) is not str or not instance:
            raise ValueError('App instance identity required')
        with closing(self.connect()) as db, db:
            row = self._owner(db)
            if json.loads(row['seed'])['identity'] != validate_identity(identity):
                raise GatewayConflict('Migration or release pair mismatch')
            previous = row['session']
            db.execute("UPDATE sessions SET status='revoked' WHERE status='connected'")
            session = uuid4().hex
            generation = row['generation'] + 1
            db.execute('INSERT INTO sessions VALUES (?,?,?,\'connected\',0,0)', (session, instance, generation))
            db.execute('UPDATE authority SET session=?,generation=?', (session, generation))
            self._append(db, 'gap', {'reason': 'session_replacement' if previous else 'session_connect', 'previous_session': previous})
            receipt = self._append(db, 'session', {'session': session, 'instance': instance, 'generation': generation})
            return {'session': session, 'generation': generation, 'through': receipt,
                    'configuration_revision': row['configuration_revision'], 'activation': row['activation']}

    def disconnect(self, session):
        with closing(self.connect()) as db, db:
            self._owner(db)
            row = db.execute('SELECT session FROM authority').fetchone()
            if row['session'] != session:
                return  # An old socket must not revoke its replacement.
            db.execute("UPDATE sessions SET status='revoked' WHERE id=?", (session,))
            db.execute('UPDATE authority SET session=NULL')
            self._append(db, 'gap', {'reason': 'session_disconnect', 'previous_session': session})

    def record(self, kind, payload, ownership=None, received_at_ms=None):
        at = now_ms() if received_at_ms is None else received_at_ms
        return self.record_many(((kind,payload,ownership,at),))[0]

    def record_many(self, records):
        """Already queued facts share durability; their received order is exact."""
        records = [(*record,now_ms()) if len(record)==3 else record for record in records]
        with closing(self.connect()) as db, db:
            self._owner(db)
            capacity = initial_revision = None

            def settle(entity, ordinal, received_at_ms):
                nonlocal capacity, initial_revision
                if capacity is None:
                    capacity = self._capacity(db)
                    initial_revision = capacity['revision']
                tracked = {key for row in capacity['devices'].values() for effect in row['effects'].values()
                           for key in (*effect['controls'], effect['sensor']) if key}
                if entity in tracked:
                    capacity.setdefault('receipts', {})[entity] = {'ordinal':ordinal, 'at_ms':received_at_ms}
                    capacity['revision'] += 1
                self._settle_capacity(db, capacity)

            # Each settlement sees only the current receipt prefix. Nothing
            # outside this transaction can see an intermediate capacity value.
            ordinals = [self._record(db, *record, settle=settle) for record in records]
            if capacity is not None and capacity['revision'] != initial_revision:
                self._save_capacity(db, capacity)
            return ordinals

    def _record(self, db, kind, payload, ownership, received_at_ms, *, settle):
        if kind not in ('observation', 'configuration', 'outcome'):
            raise ValueError('Only source observations, configuration or command outcomes may be recorded')
        if type(payload) is not dict:
            raise ValueError('Receipt payload must be an object')
        ordinal = self._append(db, kind, payload)
        if ownership is not None:
            if kind != 'observation':
                raise ValueError('Run ownership must accompany an observation')
            db.execute('UPDATE ownership SET payload=? WHERE id=1', (encoded(ownership),))
        if kind == 'configuration':
            db.execute('UPDATE authority SET configuration_revision=?', (ordinal,))
            db.execute('INSERT OR REPLACE INTO configuration VALUES (1,?,?)', (ordinal, encoded(payload)))
        elif kind == 'observation':
            entity = payload.get('entity_id')
            if type(entity) is not str or not entity:
                raise ValueError('Observation entity required')
            db.execute('INSERT OR REPLACE INTO latest VALUES (?,?,?)', (entity, ordinal, encoded(payload)))
            peaks = self._power_peaks(db)
            if observe_power_peak(peaks, payload):
                db.execute('INSERT OR REPLACE INTO records VALUES (?,?)', ('power_peaks', encoded(peaks)))
            settle(entity, ordinal, received_at_ms)
        if kind in ('configuration', 'observation'):
            saved = db.execute("SELECT payload FROM records WHERE name='ev_readiness'").fetchone()
            record = json.loads(saved[0]) if saved else None
            entity = (payload.get('options', {}).get('ev_location_entity') if kind == 'configuration'
                      else record['entity_id'] if record else None)
            if not entity:
                if saved:
                    db.execute("DELETE FROM records WHERE name='ev_readiness'")
            elif kind == 'configuration' or payload.get('entity_id') == entity:
                if kind == 'configuration':
                    latest = db.execute('SELECT payload FROM latest WHERE entity=?', (entity,)).fetchone()
                    observation = json.loads(latest[0]) if latest else None
                else:
                    observation = payload
                updated = observe_location(record, entity, observation,
                                           datetime.fromtimestamp(received_at_ms / 1000, timezone.utc))
                if updated != record:
                    db.execute('INSERT OR REPLACE INTO records VALUES (?,?)', ('ev_readiness', encoded(updated)))
        return ordinal

    @staticmethod
    def _settle_capacity(db, capacity):
        def latest(entity):
            row = db.execute('SELECT receipt,payload FROM latest WHERE entity=?', (entity,)).fetchone()
            return (row[0], json.loads(row[1])) if row else (0, None)
        reconciled = observe_capacity(capacity, db.execute('SELECT high FROM transport').fetchone()[0], latest)
        for effect, matching in reconciled:
            if not effect.get('route_id'):
                continue
            route = db.execute('SELECT payload,next_step FROM routes WHERE id=?', (effect['route_id'],)).fetchone()
            if route is None or route['next_step'] != effect['step_index']:
                continue
            if matching:
                db.execute("UPDATE routes SET next_step=next_step+1,status='active' WHERE id=?", (effect['route_id'],))
                GatewayJournal._complete_battery_release(db,_restored(route['payload']),route['next_step']+1)
            else:
                db.execute("UPDATE routes SET status='obsolete' WHERE id=?", (effect['route_id'],))

    def read(self, session, after, limit=256):
        cursor(after)
        if type(limit) is not int or not 1 <= limit <= 4096:
            raise ValueError('Invalid receipt page size')
        with closing(self.connect()) as db, db:
            _, current = self._session(db, session)
            high = db.execute('SELECT high FROM transport').fetchone()[0]
            if after < db.execute('SELECT floor FROM transport').fetchone()[0]:
                raise GatewayConflict('Receipt cursor precedes the processed gateway prefix')
            if after > high:
                raise GatewayConflict('Receipt cursor is ahead of the gateway')
            rows = db.execute('SELECT * FROM receipts WHERE ordinal>? ORDER BY ordinal LIMIT ?', (after, limit)).fetchall()
            through = rows[-1]['ordinal'] if rows else after
            if through > current['offered']:
                db.execute('UPDATE sessions SET offered=? WHERE id=?', (through, session))
            return {'receipts': [dict(ordinal=r['ordinal'], kind=r['kind'], payload=json.loads(r['payload'])) for r in rows], 'through': through, 'high': high}

    def acknowledge_delivery(self, session, through):
        cursor(through)
        with closing(self.connect()) as db, db:
            _, current = self._session(db, session)
            if through < current['delivered'] or through > current['offered']:
                raise GatewayConflict('Delivery acknowledgement is outside offered receipts')
            if through != current['delivered']:
                db.execute('UPDATE sessions SET delivered=? WHERE id=?', (through, session))
            return through

    def acknowledge_processed(self, session, through):
        cursor(through)
        with closing(self.connect()) as db, db:
            _,current=self._session(db,session)
            floor=db.execute('SELECT floor FROM transport').fetchone()[0]
            if through < floor or through > current['delivered']:
                raise GatewayConflict('Processing acknowledgement is outside delivered receipts')
            if through != floor:
                db.execute('UPDATE transport SET floor=? WHERE id=1',(through,))
                db.execute('DELETE FROM receipts WHERE ordinal<=?',(through,))
            return through

    def snapshot(self, session):
        with closing(self.connect(readonly=True)) as db:
            authority, _ = self._session(db, session)
            config = db.execute('SELECT payload FROM configuration').fetchone()
            return {'through': db.execute('SELECT high FROM transport').fetchone()[0],
                    'configuration_revision': authority['configuration_revision'],
                    'configuration': json.loads(config[0]) if config else None,
                    'observations': {r['entity']: {'receipt': r['receipt'], 'value': json.loads(r['payload'])} for r in db.execute('SELECT * FROM latest')},
                    'activation': authority['activation']}

    def activate(self, session, activation_id, proof):
        """Commit a locally verified reconciliation proof; not a public RPC.

        The composition must validate dormant app state and physical obligations
        before calling this. Neither begin() nor a delivery ACK grants authority.
        """
        if type(activation_id) is not str or not activation_id or type(proof) is not dict:
            raise ValueError('Activation identity and reconciliation proof required')
        required = {'identity', 'configuration_revision', 'through', 'app_checkpoint_sha256', 'physical_reconciliation_sha256'}
        if set(proof) != required or any(type(proof[k]) is not str or not proof[k] for k in ('app_checkpoint_sha256', 'physical_reconciliation_sha256')):
            raise ValueError('Incomplete reconciliation proof')
        cursor(proof['configuration_revision']); cursor(proof['through'])
        with closing(self.connect()) as db, db:
            row, current = self._session(db, session)
            if proof['identity'] != json.loads(row['seed'])['identity']:
                raise GatewayConflict('Activation belongs to another migration')
            prior = db.execute('SELECT proof,receipt FROM activations WHERE id=?', (activation_id,)).fetchone()
            if prior:
                if prior['proof'] != encoded(proof):
                    raise GatewayConflict('Activation identity reused with different proof')
                return {'activation': activation_id, 'receipt': prior['receipt']}
            if row['activation'] is not None:
                raise GatewayConflict('Migration already activated with another identity')
            if not row['configuration_revision'] or row['configuration_revision'] != proof['configuration_revision']:
                raise GatewayConflict('Configuration changed before activation')
            high = db.execute('SELECT high FROM transport').fetchone()[0]
            if proof['through'] > high or current['delivered'] < proof['through']:
                raise GatewayConflict('Reconcile and durably receive the declared receipt prefix before activation')
            receipt = self._append(db, 'activation', {'activation': activation_id, 'proof_sha256': digest(proof)})
            db.execute('INSERT INTO activations VALUES (?,?,?)', (activation_id, encoded(proof), receipt))
            db.execute('UPDATE authority SET activation=?', (activation_id,))
            return {'activation': activation_id, 'receipt': receipt}

    def load_record(self, name):
        if name not in PHYSICAL_RECORDS:
            raise ValueError('Unknown physical gateway record')
        with closing(self.connect(readonly=True)) as db:
            self._owner(db)
            row = (db.execute('SELECT payload FROM ownership WHERE id=1').fetchone() if name == 'ownership'
                   else db.execute('SELECT payload FROM records WHERE name=?', (name,)).fetchone())
            value = json.loads(row[0]) if row else None
            return canonicalize_capacity(value) if name == 'grid_capacity' and value is not None else value

    def save_record(self, name, value):
        if name not in PHYSICAL_RECORDS or type(value) is not dict:
            raise ValueError('Invalid physical gateway record')
        if name == 'ownership':
            decode_ownership(value)
        with closing(self.connect()) as db, db:
            self._owner(db)
            if name == 'ownership':
                db.execute('UPDATE ownership SET payload=? WHERE id=1', (encoded(value),))
            else:
                if name == 'power_peaks':
                    peaks = self._power_peaks(db)
                    merge_power_peaks(peaks, value)
                    value = peaks
                db.execute('INSERT OR REPLACE INTO records VALUES (?,?)', (name, encoded(value)))

    @staticmethod
    def _power_peaks(db):
        row = db.execute("SELECT payload FROM records WHERE name='power_peaks'").fetchone()
        return json.loads(row[0]) if row else {}

    @staticmethod
    def _capacity(db):
        row = db.execute("SELECT payload FROM records WHERE name='grid_capacity'").fetchone()
        value = json.loads(row[0]) if row else empty_capacity()
        if (value.get('schema') not in (1,2) or type(value.get('revision')) is not int or value['revision'] < 0
                or type(value.get('devices')) is not dict):
            raise JournalStorageError('Invalid durable house import accounting')
        legacy = value['schema'] == 1
        canonicalize_capacity(value)
        if legacy:
            # Rebuild only derived battery capability metadata from the
            # already-admitted installation/routes. Historical outcomes stay
            # untouched. Persisted completion bounds dispatch above; the old
            # request expiry also bounds it when no completion was retained.
            physical = db.execute("SELECT payload FROM records WHERE name='physical'").fetchone()
            installation = json.loads(physical[0]) if physical else None
            if installation:
                options, catalog = installation['options'], installation['catalog']
                model = {'mode':options['battery_mode_entity'],'charge':options['battery_charge_limit_entity'],
                         'charge_max_w':catalog['charge_max_w']}
                for row in value['devices'].values():
                    for effect in [*row['effects'].values(), *([row['settled']] if row.get('settled') else [])]:
                        if effect['logical'] == 'battery' and model['mode'] in effect['controls']:
                            effect['native_model'] = model
                    for command_id,effect in row['effects'].items():
                        if effect['logical'] != 'battery':
                            continue
                        command = db.execute('SELECT route_id,step_index,finished_at_ms FROM commands WHERE command_id=?',(command_id,)).fetchone()
                        if command is None or command['route_id'] is None:
                            continue
                        route = db.execute('SELECT payload FROM routes WHERE id=?',(command['route_id'],)).fetchone()
                        payload = _restored(route[0]) if route else None
                        if payload is None:
                            continue
                        step = payload['proposal']['steps'][command['step_index']]
                        if step['evidence'] == 'sigen-modbus-v2.9-ess-pv-first':
                            upper = payload['effect']['request']['valid_until_ms']
                            if command['finished_at_ms'] is not None:
                                upper = min(upper,command['finished_at_ms'])
                            effect.update(route_id=command['route_id'],step_index=command['step_index'],
                                latest_effect_ms=upper+step['latest_effect_delay_ms'])
        return value

    @staticmethod
    def _save_capacity(db, value):
        db.execute('INSERT OR REPLACE INTO records VALUES (?,?)', ('grid_capacity', encoded(value)))

    def coordinate_capacity(self, operation, value):
        """Serialize support intent and caps with native preparation and evidence."""
        with closing(self.connect()) as db, db:
            self._owner(db)
            capacity = self._capacity(db)
            state = capacity.setdefault('coordination', {'withdrawal':None, 'caps':{}, 'intents':{}})
            if operation == 'intention':
                state['intents'][value['device']] = compact_device_intent(value)
            elif operation == 'withdrawal':
                previous = state['withdrawal']
                if previous is not None and previous['context'] == value['context']:
                    if (value['request_revision'] < previous['request_revision'] or
                            value['request_revision'] == previous['request_revision'] and
                            (value['request_id'],value['controls']) != (previous['request_id'],previous['controls'])):
                        raise GatewayConflict('Battery target request superseded')
                if previous == value:
                    return capacity
                state['withdrawal'] = value
            elif operation == 'caps':
                state['caps'].update(value)
            elif operation == 'remove_cap':
                state['caps'].pop(value, None)
            else:
                raise ValueError('Unsupported capacity coordination operation')
            capacity['revision'] += 1
            self._save_capacity(db,capacity)
            return capacity

    def prepare_command(self, command, effect=None):
        payload = command.payload()
        fingerprint = sha256(payload.encode()).hexdigest()
        with closing(self.connect()) as db, db:
            owner = self._owner(db)
            previous = db.execute('SELECT digest,status FROM commands WHERE command_id=?', (command.id,)).fetchone()
            if previous:
                if previous['digest'] != fingerprint:
                    raise GatewayConflict('Command identity reused with different content')
                return {'status':previous['status'], 'capacity':self._capacity(db)}
            if db.execute('SELECT 1 FROM inherited_commands WHERE command_id=?', (command.id,)).fetchone():
                raise GatewayConflict('Imported command identities are historical evidence only')
            if owner['activation'] is None or (owner['session'] is None and not isinstance(command, ObligationCommand)):
                raise GatewayConflict('Gateway has no activated app session')
            route_id = command.route_id if isinstance(command, RoutedCommand) else None
            index = command.step_index if isinstance(command, RoutedCommand) else None
            if route_id:
                route = db.execute('SELECT * FROM routes WHERE id=?', (route_id,)).fetchone()
                if route is None or route['session'] != owner['session'] or route['next_step'] != index:
                    raise GatewayConflict('Battery step is outside its admitted route')
                repeat = route['status'] == 'uncertain' and _restored(route['payload'])['proposal']['steps'][index]['repeat_identical']
                if route['status'] != 'active' and not repeat:
                    raise GatewayConflict('Battery route requires physical reconciliation')
            db.execute("INSERT INTO commands VALUES (?,?,?,?,'prepared',?,NULL,NULL,?,?)",
                       (command.id, fingerprint, _pack(payload), ('physical:'+self.boot) if isinstance(command, ObligationCommand) else owner['session'], now_ms(), route_id, index))
            capacity = self._capacity(db)
            through = db.execute('SELECT high FROM transport').fetchone()[0]
            if effect is not None and isinstance(command, RoutedCommand):
                effect = {**effect, 'latest_effect_ms':command.latest_effect_ms,
                          'route_id':command.route_id, 'step_index':command.step_index}
            prepare_capacity(capacity, command.id, effect, through)
            self._save_capacity(db, capacity)
            return {'status':'new', 'capacity':capacity}

    def mark_dispatch(self, command_id):
        # Queued synchronously immediately before the native service. Reports
        # already queued during prepare cannot be mistaken for its response.
        with closing(self.connect()) as db, db:
            self._owner(db)
            capacity = self._capacity(db)
            through = db.execute('SELECT high FROM transport').fetchone()[0]
            dispatch_capacity(capacity, command_id, through, now_ms())
            self._save_capacity(db, capacity)

    def finish_command(self, command, status, reason=None):
        if status not in ('not_sent', 'service_returned', 'uncertain'):
            raise ValueError('Unknown command outcome')
        with closing(self.connect()) as db, db:
            self._owner(db)
            changed = db.execute("UPDATE commands SET status=?,finished_at_ms=?,reason=? WHERE command_id=? AND digest=? AND status='prepared'",
                (status, now_ms(), reason, command.id, sha256(command.payload().encode()).hexdigest())).rowcount
            if changed:
                command_row = db.execute('SELECT route_id,step_index FROM commands WHERE command_id=?', (command.id,)).fetchone()
                if command_row['route_id']:
                    if status == 'service_returned':
                        db.execute("UPDATE routes SET next_step=next_step+1,status='active' WHERE id=? AND next_step=? AND status!='obsolete'", (command_row['route_id'], command_row['step_index']))
                        route = db.execute('SELECT payload,next_step FROM routes WHERE id=?', (command_row['route_id'],)).fetchone()
                        self._complete_battery_release(db,_restored(route['payload']),route['next_step'])
                    elif status == 'uncertain':
                        db.execute('UPDATE routes SET status=? WHERE id=? AND next_step=? AND status!="obsolete"', (status, command_row['route_id'],command_row['step_index']))
                self._append(db, 'outcome', {'command_id': command.id, 'status': status, 'reason': reason})
            capacity = self._capacity(db)
            finish_capacity(capacity, command.id, status)
            self._settle_capacity(db, capacity)
            self._save_capacity(db, capacity)
            return capacity

    def admit_route(self, session, route_id, payload):
        content = encoded(payload)
        with closing(self.connect()) as db, db:
            self._session(db, session)
            existing = db.execute('SELECT session,payload FROM routes WHERE id=?', (route_id,)).fetchone()
            if existing:
                if existing['session'] != session or _unpack(existing['payload']) != content:
                    raise GatewayConflict('Route identity reused with different admission')
                return
            db.execute("INSERT INTO routes VALUES (?,?,?,0,'active')", (route_id, session, _pack(content)))
            self._complete_battery_release(db,payload,0)

    @staticmethod
    def _complete_battery_release(db, payload, completed_steps):
        # Admission verifies the native baseline. Completion belongs in the
        # same transaction as the last outcome, so a lost reply or a restart
        # cannot leave HA believing an app-completed handback is still due.
        if payload['effect']['purpose'] != 'release' or completed_steps != len(payload['proposal']['steps']):
            return
        row = db.execute("SELECT payload FROM records WHERE name='battery_obligation'").fetchone()
        obligation = json.loads(row['payload'])
        obligation['pending'] = False
        db.execute("UPDATE records SET payload=? WHERE name='battery_obligation'", (encoded(obligation),))

    def read_route(self, session, route_id):
        with closing(self.connect(readonly=True)) as db:
            self._session(db, session)
            row = db.execute('SELECT * FROM routes WHERE id=?', (route_id,)).fetchone()
            if row is None or row['session'] != session:
                raise GatewayConflict('Route is not admitted to this session')
            return dict(payload=_restored(row['payload']), next_step=row['next_step'], status=row['status'])

    def begin_operation(self, session, operation):
        """Reserve one whole semantic operation before capture or native preparation.

        An interrupted operation is never run again. Its native outcomes and
        captured originals remain available for observation-driven reconciliation.
        """
        content = encoded(operation)
        with closing(self.connect()) as db, db:
            self._session(db, session)
            prior = db.execute('SELECT payload,result FROM operations WHERE id=?', (operation['request_id'],)).fetchone()
            if prior:
                if _unpack(prior['payload']) != content:
                    raise GatewayConflict('Operation identity reused with different content')
                return {'state':'completed', 'result':_restored(prior['result'])} if prior['result'] is not None else {'state':'interrupted'}
            db.execute('INSERT INTO operations VALUES (?,?,?,NULL)', (operation['request_id'], session, _pack(content)))
            return {'state':'new'}

    def finish_operation(self, operation, result):
        with closing(self.connect()) as db, db:
            self._owner(db)
            prior = db.execute('SELECT payload,result FROM operations WHERE id=?', (operation['request_id'],)).fetchone()
            if prior is None or _unpack(prior['payload']) != encoded(operation):
                raise GatewayConflict('Operation was not reserved')
            if prior['result'] is not None and _unpack(prior['result']) != encoded(result):
                raise GatewayConflict('Operation already has a different outcome')
            db.execute('UPDATE operations SET result=? WHERE id=?', (_pack(encoded(result)), operation['request_id']))

    def command_outcome(self, command_id):
        with closing(self.connect(readonly=True)) as db:
            self._owner(db)
            row = db.execute('SELECT status,reason FROM commands WHERE command_id=?', (command_id,)).fetchone()
            return dict(row) if row else None

    def resume(self, session, configuration_revision, through):
        cursor(through)
        with closing(self.connect(readonly=True)) as db:
            owner,current = self._session(db,session)
            if owner['activation'] is None or configuration_revision != owner['configuration_revision'] or current['delivered'] < through:
                raise GatewayConflict('Receive and reconcile the activated runtime before resuming')
            return {'activation':owner['activation']}
