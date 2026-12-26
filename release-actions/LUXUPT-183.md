# LUXUPT-183

Before this release is deployed to production, infra switches off the check that polls LuxUPT at the production host's own name on port 11000: nothing answers on ports 11000 and 11001 any more, so it would raise an alarm. The check on the site's own https name stays. After the deploy, `NGINX_PORT_PRIMARY` and `NGINX_PORT_SECONDARY` in the production env file are read by nothing and can go.
