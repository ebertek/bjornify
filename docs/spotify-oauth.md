# Spotify grant lifecycle

The CLI and Discord share two independent local grants. Each has a private state file
beside its cache. A local disconnect advances that grant's generation and deletes its
credentials. An OAuth exchange or refresh opened earlier cannot write into the new
generation. OS file locks serialize state changes and per-grant refreshes. The state
lock is held only during local file operations, so disconnect can finish while an
OAuth request is waiting for Spotify.

The bot stops refreshing a deliberately disconnected Web API grant and stops sending
reauthorization alerts for it. It invalidates pending HTTPS callbacks and stops
Connect pairing for disconnected grants. An already-dispatched request may finish
at Spotify, while its response can no longer restore forgotten credentials. Reconnect
explicitly using the appropriate authorization command.

Search and autocomplete results belong to the grant that started the request.
Björnify discards results from an older grant and rejects a stale dropdown
selection before queueing. The autocomplete worker remains occupied until an
already-dispatched request finishes. Reauthorization notices check the grant
again after Discord destination lookup. A notice already dispatched can finish,
while its delivery marker is written only for the same grant.

Status uses local cache fields and the local clock. For a newly authorized Dashboard
Web API grant, Björnify records the original authorization time and shows the estimated
refresh-token expiry based on Spotify's published 180-day lifetime. Access-token refresh
and refresh-token rotation preserve that original time. Legacy caches have unknown
refresh expiry. The independent desktop playback grant has its own lifecycle.
[Spotify refresh tokens](https://developer.spotify.com/personal/documentation/web-api/concepts/refresh-tokens)

Get Playback State (`GET /me/player`) and available devices require
`user-read-playback-state`. Playback writes use `user-modify-playback-state`.
Search and track lookup need no additional user scope. The Rust preflight also uses
`GET /me/player`. Björnify does not call `/me/player/currently-playing`, so new
authorization requests omit `user-read-currently-playing`. Existing grants with that
extra scope keep working.
[Spotify Get Playback State](https://developer.spotify.com/personal/documentation/web-api/reference/get-information-about-the-users-current-playback)

The queue switch gates only the private Sonos queue path. Status reads neither
grant from Spotify and does not probe Sonos. Web API authorization and status,
Connect pairing, token refresh, and read-only diagnostics can still run with
the queue switch off.
