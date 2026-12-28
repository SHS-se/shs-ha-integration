# Notifications

**First part, 16 December 2026.** The notification framework was deferred until
it had a specification ([review](controller-architecture-review.md)). The user
asked for a push notification when a heat pump is stopped for its protection.
This specifies and implements what that needs, so later notices can use it.

| Question | Answer |
|---|---|
| Triggers | Three, described below. Any other trigger needs the user's explicit requirement. |
| Channels | A push to each phone chosen for that kind of notification. Heat pump protection is also always shown in Home Assistant. |
| Configuration | The app's **Notifications** settings tab: for each kind a short explanation and one checkbox for each phone that has the Home Assistant app. No phone is chosen until the user does. |
| Duplicates | Each event has an identity and is sent once to each phone. |
| Delivery | The notice is saved before it is sent. A phone that fails is retried after 1, 5 and then every 15 minutes, across restarts, and dropped after 24 hours, or earlier when the notice would no longer be useful. One phone failing does not delay another. |
| Failure | Sending never delays or stops control. |

A notice says what happened, what SHS is doing about it, and what the user can
do. It is sent from the Home Assistant side (`shs_core/notifications.py`), so it
does not depend on the website being connected.

A new kind needs a `notify_phones_<kind>` field in `shs_core/configuration_fields.py`
and posts under the same `<kind>`. The tab lists it without further changes.

## Heat pump protection

Sent when [heat pump protection](heat-pump-protection.md) trips. It is sent at once,
at any hour, because it is about something that can damage equipment. A later trip
of the same device is a new event.

## Plug in the car

User requirement, 16 December 2026: a reminder when the car is at home, not plugged
in and planned to charge. It comes in good time, about an hour ahead, and at a time
when the user is likely to be up: not at 02:00, and 23:00 at the latest.

The plan keeps charging an unplugged car ([plan contract](authoritative-plan-contract.md)).
The app sends Home Assistant the accepted plan's next charging period, and
`shs_core/car_plug_reminder.py` checks the car once a minute.

| Question | Answer |
|---|---|
| When | One hour before charging starts. If that is 22:30 or later, or before 07:00, at 22:30 that evening. Times are the home's. |
| Never | Between 23:00 and 07:00. A push still undelivered at 23:00, or when the charging period ends, is dropped. |
| Car came home late, or the plan changed | As soon as the conditions hold, after the car has been home and unplugged for 10 minutes. From 07:00 this includes charging that should already have begun. |
| Needs | The car's connection and location. A missing reading sends nothing. |
| Not sent | When SHS is not controlling the car, when the car is excluded, and while vacation mode is on, because nobody is home to plug it in. |
| Repeated | Not within 12 hours, unless the car has been plugged in or away in between. |

## Planning has stopped

User requirement, 28 December 2026: "if the server fails to create a plan I want to
know about it immediately". That day production planning failed every 15 minutes, and
only opening the app showed it, because devices keep following the accepted plan.

The app sends Home Assistant the accepted plan's times and the server's planning
failure, if there is one. `shs_core/planning_alert.py` checks them every 10 seconds.

| Question | Answer |
|---|---|
| When | As soon as the server reports that it could not create a plan, at any hour and also in vacation mode. |
| The server says nothing | When the accepted plan is 26 hours old. A plan is made every day, so this covers a server that is down or keeps retrying, and an app that has stopped. |
| Repeated | Once for each accepted plan. Later failed attempts are the same event; after a new plan is accepted, the next failure is a new one. |
| Not sent | While planning is turned off. |
| Limit | Home Assistant sends it, so nothing is sent while Home Assistant itself is down or offline. |
