"""Describe Resolve API coverage without suggesting unimplemented operations work."""

from video_studio.resolve_api_catalog import inventory

# These methods are used only by the local read-only connectivity probe. They
# are not yet exposed as independently callable tenant or agent operations.
PROBE_METHODS = frozenset({("Resolve", "GetProductName"), ("Resolve", "GetVersionString")})


def capability_report(reference=None) -> dict:
    """Compare a reference with FilmFusion's verified integration surface."""
    classes = inventory() if reference is None else inventory(reference)
    methods = [
        {
            "object": object_name,
            "method": method,
            "status": "probe_only" if (object_name, method) in PROBE_METHODS else "not_implemented",
            "agent_callable": False,
        }
        for object_name, names in sorted(classes.items())
        for method in names
    ]
    return {
        "source": "installed_resolve_python_reference" if reference is None else "supplied_resolve_python_reference",
        "methods": methods,
        "counts": {
            "documented": len(methods),
            "probe_only": sum(method["status"] == "probe_only" for method in methods),
            "agent_callable": 0,
        },
    }
