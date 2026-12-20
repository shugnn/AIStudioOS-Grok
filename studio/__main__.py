from studio.cli import main, _configure_stdio

if __name__ == "__main__":
    _configure_stdio()
    raise SystemExit(main())
