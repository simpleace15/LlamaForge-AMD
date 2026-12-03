"""App version stamp: what revision is this panel?

Images built by CI get /app/.version.json stamped at image build time (git
sha, build date, and the llama.cpp ref baked into the engine binary). Source
checkouts have no stamp and answer mode "dev" — the Build/Update tab remains
the authoritative engine-currency view there.
"""
import json
import os


def read():
    """Return {version, git_sha, built_at, llamacpp_ref, mode}."""
    stamp_path = os.environ.get("LLAMAFORGE_VERSION_FILE") or "/app/.version.json"
    try:
        with open(stamp_path, encoding="utf-8") as f:
            d = json.load(f)
        sha = str(d.get("git_sha") or "")
        return {"version": (sha[:7] or "unknown") if sha else "unknown",
                "git_sha": sha or None,
                "built_at": d.get("built_at") or None,
                "llamacpp_ref": d.get("llamacpp_ref") or None,
                "mode": "image"}
    except (OSError, ValueError):
        pass
    return {"version": "dev", "git_sha": None, "built_at": None,
            "llamacpp_ref": os.environ.get("LLAMACPP_REF") or None,
            "mode": "source"}
