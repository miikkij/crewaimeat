import sys

if "--self-check" in sys.argv:
    from crewaimeat.aimeatagency.selfcheck import main as check

    raise SystemExit(check())

if "--stop" in sys.argv:
    from crewaimeat.aimeatagency.shell import stop_left

    raise SystemExit(stop_left())

from crewaimeat.aimeatagency.app import main

main()
