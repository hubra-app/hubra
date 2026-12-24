### Fixed

- **Daily overview in Discord only once a day**: the platform bot could post the 08:00 daily overview several times on one day when a Redis call timed out on a slow tick: the bot then fell back to the worker process's own memory, which a recycled worker child no longer has. The event log now records that the day's overview ran, and when Redis does not answer the bot waits for the next minute. docs/discord.md. <!-- for: staff -->

<!-- de -->

### Fixed

- **Tagesübersicht in Discord nur einmal am Tag**: Der Plattform-Bot konnte die Tagesübersicht um 08:00 mehrmals am selben Tag posten, wenn eine Redis-Abfrage bei einem langsamen Durchlauf zu lange dauerte: Der Bot wich dann auf den Speicher des Worker-Prozesses aus, den ein neu gestarteter Worker nicht mehr hat. Das Ereignisprotokoll hält jetzt fest, dass die Übersicht des Tages lief, und wenn Redis nicht antwortet, wartet der Bot auf die nächste Minute. docs/discord.md. <!-- for: staff -->
