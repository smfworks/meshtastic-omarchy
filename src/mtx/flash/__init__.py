"""Device flashing: firmware library, official-release downloads, device listing and flash jobs.

Everything here except :mod:`.fetch` and the online half of :mod:`.catalog` works with no
internet. Flashing tools are local: esptool is a Python dependency of this package and is
run from the installed environment, never downloaded at flash time.
"""
