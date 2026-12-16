# Notifications

**First part, 16 December 2026.** The notification framework was deferred until
it had a specification ([review](controller-architecture-review.md)). The user
asked for a push notification when a heat pump is stopped for its protection.
This specifies and implements what that needs, so later notices can use it.

| Question | Answer |
|---|---|
| Triggers | One: [heat pump protection](heat-pump-protection.md) trips. Any other trigger needs the user's explicit requirement. |
| Timing | Immediately, at any hour. Only for something that can damage equipment or the home. |
| Location | Not used. |
| Channels | A Home Assistant notification always. A push to each chosen phone, unless that kind of notification is turned off. |
| Configuration | The app's **Notifications** settings tab: one checkbox with a short explanation for each kind of notification, and one for each phone that has the Home Assistant app. Each kind is on until the user turns it off. No phone is chosen until the user does. |
| Duplicates | Each event has an identity and is sent once to each phone. A later trip of the same device is a new event. |
| Delivery | The notice is saved before it is sent. A phone that fails is retried after 1, 5 and then every 15 minutes, across restarts, and dropped after 24 hours. One phone failing does not delay another. |
| Failure | Sending never delays or stops control. |

A notice says what happened, what SHS is doing about it, and what the user can
do. It is sent from the Home Assistant side (`shs_core/notifications.py`), so it
does not depend on the app or the website being connected.

A new kind needs a `notify_<kind>` switch in `shs_core/configuration_fields.py`, with
its default in `configuration_schema.py`, and posts under the same `<kind>`. The tab
lists it without further changes.

The earlier example of an unplugged car with planned charging is not included.
