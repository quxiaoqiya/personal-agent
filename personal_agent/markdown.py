"""Escape untrusted text before rendering the optional starter reports."""

from html import escape
import re


def markdown_text(value: str) -> str:
    single_line = " ".join(value.split())
    return re.sub(r"([\\`*_\[\]~])", r"\\\1", escape(single_line, quote=False))
