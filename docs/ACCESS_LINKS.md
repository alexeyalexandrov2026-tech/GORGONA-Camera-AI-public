# Personal access links

The Phone screen in Desktop and the browser creates a named access link per
person/device and connection. New links have no expiry. A duplicate name and
connection is rejected; creating another link requires revoking the previous
one. The link is shown only when issued. The server stores its digest, not its
secret. Existing paired-device credentials remain compatible and keep their
previous expiry settings.

`POST /api/network/links` accepts `{name, connection, address?, owner?}`.
The name is nonempty and at most 60 characters. `connection` is `internet`
(direct HTTPS camera access), `lan` (an enabled, assigned local IPv4 address),
or `control` (Cloudflare events/control, without camera media). The default is
view-only. An administrator link is an explicit choice for the owner's device
and can only be issued from the local computer. Existing CSRF and administrator
authorization checks protect creation. Public ingress does not permit creation.

The version-1 response is `{schema_version: 1, id, name, url, expires: 0,
access: "view"|"admin", connection, video_available}` with `Cache-Control:
no-store`. The URL carries the secret in `#pair=`, not in the HTTP query. Normal
session expiry is retained; opening a valid link signs in again. Link expiry is
independent of session expiry.

`GET /api/network/tokens` lists metadata without credentials.
`DELETE /api/network/tokens/{id}` requires administrator rights and CSRF and
invalidates the credential and all its active sessions. A persistence failure
returns 503 and preserves the previous access state. Revoking one link does
not affect the others. Old QR endpoints now return authenticated 410 responses.

No-expiry access does not guarantee continuous network availability. Local
camera links require the same local IP; direct Internet camera links require
the same public address and may not work inside a router without NAT loopback.
The configured Cloudflare hostname is stable and works from either network,
but its existing media boundary still prohibits video. No routes or firewall
rules are changed by issuing a link.
