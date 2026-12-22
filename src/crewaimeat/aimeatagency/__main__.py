import sys

if "--self-check" in sys.argv:
    from crewaimeat.aimeatagency.selfcheck import main as check

    raise SystemExit(check())

from crewaimeat.aimeatagency.app import main

main()
