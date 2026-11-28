"""Custom template tags and filters for BKS-CMS."""

from django import template

register = template.Library()


@register.filter
def replace(value, arg):
    """
    Replace all occurrences of a substring with another substring.
    
    Usage: {{ value|replace:"old,new" }}
    Example: {{ "hello_world"|replace:"_, " }} -> "hello world"
    """
    if not isinstance(value, str):
        value = str(value)
    
    if "," not in arg:
        return value
    
    old, new = arg.split(",", 1)
    return value.replace(old, new)


@register.filter
def replace_underscore(value):
    """Replace underscores with spaces and title case."""
    if not isinstance(value, str):
        value = str(value)
    return value.replace("_", " ").title()