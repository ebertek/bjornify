# Spotify request handling

The Discord process suppresses new Web API calls during a cooldown across search,
autocomplete, playback, polling, and the Sonos Web API preflight. Spotify documents quota
sharing across Personal apps owned by one developer and leaves endpoint buckets unpublished.
Björnify conservatively uses one local scope for the entire Web API. Other applications, CLI
invocations and already-dispatched requests run independently.

Quota exhaustion and ordinary throttling have independent deadlines. A usable Spotify
`Retry-After` value sets the minimum local delay. An absent or unusable header triggers a
five-second local backoff, with no estimate of the provider's quota reset. A suppressed
request returns immediately. No playback command is queued for replay after the cooldown. The
native Sonos preflight reports only the 429 category and delay back to the Discord process and
exits before sending a private queue command.

Autocomplete waits briefly for typing to settle and shares one running search across identical
inputs. It drops stale requests or requests that exceed the Discord response budget. The
worker slot is held until the blocking request actually finishes. Suggestions live only as
long as that request and its waiting interactions. Slash command search and track selection
continue to work independently.

[Spotify Personal quotas and rate
limits](https://developer.spotify.com/personal/documentation/web-api/concepts/rate-limits-personal)

The restricted Sonos fallback requires an explicit device-restriction reason or message and
the existing Sonos identity checks. Account, scope, Premium, policy and other generic denials
stop at the public API. The private command is attempted once. An acknowledgment leaves
delivery unverified, and a timeout or unconfirmed write leaves the outcome unknown. Check the
Spotify queue before repeating either request.
