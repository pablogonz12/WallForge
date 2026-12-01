import sys

if "--session-start" in sys.argv:
    from .autostart import start_session as main
elif "--daemon" in sys.argv:  # light path: no GTK/Adw imports
    from .daemon import main
else:
    from .app import main

sys.exit(main())
