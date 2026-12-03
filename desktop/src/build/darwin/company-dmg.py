"""Show the installer in Finder and retain the app path used by existing updaters."""

import os
import stat

files = [(defines["app"], ".payload/mosswork.app"), defines["installer"]]
symlinks = {"mosswork.app": ".payload/mosswork.app"}
background = defines["background"]
format = "UDZO"
filesystem = "HFS+"
window_rect = ((150, 120), (540, 280))
icon_size = 100
text_size = 14
icon_locations = {"安装 mosswork.app": (270, 147)}
hide_extensions = ["安装 mosswork.app"]
show_status_bar = False
show_toolbar = False
show_pathbar = False
show_sidebar = False


def create_hook(volume, options):
    # Hide only the compatibility link. ditto follows it and copies a visible app.
    os.chflags(os.path.join(volume, "mosswork.app"), stat.UF_HIDDEN, follow_symlinks=False)
