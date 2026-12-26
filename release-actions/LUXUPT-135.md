# LUXUPT-135

Tell users in the release notes:

- **Logout** signs a user out on every device, not only the one they clicked it on. A page left open from before the upgrade shows "Method Not Allowed" when its Logout link is clicked: reload the page first.
- LuxUPT refuses a form that another site's page sends. `ALLOWED_HOSTS` must name the address people type in the browser. Behind a proxy that passes a different name on, signing in shows "Cross-site request refused" until the browser's name is added.
- A public port other than 443 or `WEB_PORT` must be in `PUBLIC_PORTS` when it is opened over plain HTTP, or by an old browser (Safari before 16.4) over HTTPS.
- A proxy in front of LuxUPT must not add `Referrer-Policy: no-referrer`: with it, every form is refused with "Cross-site request refused". LuxUPT sends its own policy.
- Nothing to set for our own sites: each is reached on 443 and on its `WEB_PORT`.
