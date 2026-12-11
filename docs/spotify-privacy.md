# Spotify privacy and data cleanup

Björnify is a self-hosted Discord application. Contact your instance owner for questions about your
information or to request deletion. The application uses Spotify credentials to search and control
playback. It sends requested track details and now-playing information to Discord, including content
and artwork links when available. It does not publish playback history, sell data, or track users
across sites. The app's OAuth callback uses no cookies or browser analytics. Spotify and Discord
handle their own sites, app sessions and browser preferences.

| Data                                | Local handling                                                                                                                                                                                                      |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Web API and Connect playback grants | Two separate files under `/app/secrets`. Protect the volume and any backups. Use the local disconnect operation to forget either grant.                                                                             |
| Search, track and playback metadata | Used to respond to commands. Autocomplete and selection data are temporary. The most recent device ID and restricted flag are kept briefly in memory to recover a missing playback session.                         |
| Logs and diagnostics                | Normal playback logs record outcomes and technical categories. Explicit CLI diagnostics can include private details. Keep exports private and delete them after troubleshooting.                                    |
| Discord messages                    | Slash playback and pairing responses are private to the requester. Björnify attempts to delete short-lived metadata replies and expired selection prompts. User messages and old bot replies can remain in Discord. |

When disconnecting, forget the relevant local grant and remove any retained diagnostics, older
listening logs or messages, and backed-up copies under your control. Stop processing and complete
cleanup within five days, as required by Spotify. Local forgetting and provider-side revocation are
separate steps. Remove an app's Spotify access through [Manage
apps](https://www.spotify.com/account/apps/) if listed. Manage desktop playback separately in the
Spotify account. [Spotify developer
policy](https://developer.spotify.com/personal/documentation/policy)

Discord autocomplete and select options cannot display an image or clickable per-option link.
Björnify puts branding and links in the accompanying select message and now-playing embed when a
content link is available. Plain-text confirmations identify Spotify and link the track. Discord
controls the rendering and lifetime of its messages and media previews.

Spotify's Developer Terms also call for a pre-install privacy notice and an enforceable end-user
agreement covering warranties, derivative works and reverse engineering, liability and Spotify's
enforcement rights. The instance owner must put the applicable agreement and disclosures in place
before providing access. This repository notice describes the app's data handling. [Spotify
Developer Terms, Users &
Data](https://developer.spotify.com/personal/documentation/terms#section-v-users-data)
