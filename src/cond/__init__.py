"""Conan Exiles Legacy dedicated server container runtime.

A single Python process owns the container lifecycle: SteamCMD installs and
updates, Workshop mod staging, world backups, and the game process itself.
"""

__version__ = "1.0.0"

# Steam constants for the Legacy (UE4) dedicated server.
APP_ID = 443030
WORKSHOP_APP_ID = 440900
BRANCH = "conan-exiles-legacy"
EXE_REL = "ConanSandbox/Binaries/Win64/ConanSandboxServer-Win64-Shipping.exe"
MANIFEST_REL = f"steamapps/appmanifest_{APP_ID}.acf"
