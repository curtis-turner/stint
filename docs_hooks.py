"""MkDocs hooks: stamp the built docs with the package version.

The footer's copyright slot renders ``config.copyright`` (as HTML), so
the live site always shows which release the docs describe. The value is
read at BUILD time — every merge to main redeploys the site
(`.github/workflows/docs.yml`) with the bumped version, and a stale
deploy becomes obvious instead of invisible.
"""


def on_config(config, **kwargs):
    from stint import __version__

    config["copyright"] = f"stint {__version__} · docs track <code>main</code> and rebuild on every merge"
    return config
