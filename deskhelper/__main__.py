import sys
import traceback

from . import userdata
from .config import load_config


def main():
    cfg = load_config()
    try:
        from .ui import App
        App(cfg).run()
    except Exception:
        userdata.log(traceback.format_exc())
        try:
            import tkinter
            from tkinter import messagebox
            r = tkinter.Tk()
            r.withdraw()
            messagebox.showerror("Desk Helper", "Desk Helper couldn't start. Details are in:\n" + userdata.log_path())
        except Exception:
            print(traceback.format_exc(), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
