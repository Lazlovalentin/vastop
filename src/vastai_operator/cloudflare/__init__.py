"""Cloudflare Tunnels for rentals, an optional component of the operator.

``routes.py`` runs in the operator and asks for a tunnel; ``controller.py`` is a
process of its own (``python -m vastai_operator.cloudflare``) that owns the
Cloudflare API token and does the rest.
"""
