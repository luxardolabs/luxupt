# LUXUPT-144: Protect host change needs the secrets retyped (ffd5713)

- **Heads-up for the release notes.** Saving the Protect settings with a base URL on a new host is
  refused until the stored API key and password are each retyped or removed in the same save; while
  the key or password comes from the environment, the host can only be changed in the environment.
