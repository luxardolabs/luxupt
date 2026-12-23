# Release steps

1. **Before the first production deploy of this version:** the production node's `luxupt-network` needs a subnet, because nginx has a pinned address on it. Check it with `docker network inspect luxupt-network`. When the subnet is not 172.28.48.0/24, stop the stack, remove the network, create it with that subnet and start the stack again. This is a short outage.
1. **Before the first dev deploy:** set `APP_FRONT_ADDRESS=172.28.48.11` in the first dev site's env file and `172.28.48.12` in the second's.
1. **Tell everyone who upgrades:** the app does not migrate its database. Every upgrade runs `docker compose run --rm luxupt alembic -c app/alembic.ini upgrade head` before the start, or the new version refuses to start and names the command.
1. **Tell everyone who copied `.env.example`:** a `WEB_SESSION_SECRET` that starts with `changeme` is ignored, since it is public. Unset it or set one of your own. Everyone signs in once more.
1. **Tell everyone behind a proxy of their own:** set `FORWARDED_ALLOW_IPS` as docs/configuration.md shows, so the sign-in throttle tells visitors apart.
