import os
os.environ.setdefault("PYDEVD_DISABLE_FILE_VALIDATION", "1")

import re
import sys
import warnings

from typing import Optional
from types import FrameType

from ipykernel.connect import get_connection_file
from ipykernel.inprocess.ipkernel import InProcessInteractiveShell
from ipykernel.zmqshell import ZMQInteractiveShell
from IPython import get_ipython
from IPython.terminal.interactiveshell import TerminalInteractiveShell
from qtconsole.client import QtKernelClient
from qtconsole.inprocess import QtInProcessKernelManager
from qtconsole.rich_jupyter_widget import RichJupyterWidget
from qtpy.QtGui import QColor


from napari.utils.naming import CallerFrame


_PREF_LIST = ["napari.", "napari_console.", "in_n_out.", "qtpy.", "vispy.", "app_model."]


def str_to_rgb(arg):
    """Convert an rgb string 'rgb(x,y,z)' to a list of ints [x,y,z]."""
    return list(
        map(int, re.match(r'rgb\((\d+),\s*(\d+),\s*(\d+)\)', arg).groups())
    )


"""
set default asyncio policy to be compatible with tornado

Tornado 6 (at least) is not compatible with the default
asyncio implementation on Windows

Pick the older SelectorEventLoopPolicy on Windows
if the known-incompatible default policy is in use.

FIXME: if/when tornado supports the defaults in asyncio,
remove and bump tornado requirement for py38
borrowed from ipykernel:  https://github.com/ipython/ipykernel/pull/456
"""
if sys.platform.startswith("win"):
    import asyncio

    try:
        from asyncio import (
            WindowsProactorEventLoopPolicy,
            WindowsSelectorEventLoopPolicy,
        )
    except ImportError:
        pass
        # not affected
    else:
        if (
            type(asyncio.get_event_loop_policy())
            is WindowsProactorEventLoopPolicy
        ):
            # WindowsProactorEventLoopPolicy is not compatible with tornado 6
            # fallback to the pre-3.8 default of Selector
            asyncio.set_event_loop_policy(WindowsSelectorEventLoopPolicy())




class QtConsole(RichJupyterWidget):
    """Qt view for the console, an integrated IPython terminal in napari.

    This Qt console will automatically embed the first caller namespace when
    not in napari by walking up the frame.

    Parameters
    ----------
    max_depth : int
        maximum number of frames to consider being outside of napari.
    style_sheet: str
        String representing the style sheet the console should follow
    font_size : int, optional
        Font size in points for the console text. If not given, the
        default (napari theme / Qt) font size is used. Providing a
        larger size can improve readability/accessibility.

    Attributes
    ----------
    kernel_client : qtconsole.inprocess.QtInProcessKernelClient,
                    qtconsole.client.QtKernelClient, or None
        Client for the kernel if it exists, None otherwise.
    shell : ipykernel.inprocess.ipkernel.InProcessInteractiveShell,
            ipykernel.zmqshell.ZMQInteractiveShell, or None.
        Shell for the kernel if it exists, None otherwise.
    """

    min_depth: Optional[int]

    def __init__(self, viewer: 'napari.viewer.Viewer', *, min_depth: int = 1, style_sheet: str = '', font_size: Optional[int] = None):
        super().__init__()

        self.viewer = viewer

        self.min_depth = min_depth

        user_variables = {'viewer': self.viewer}

        # this makes calling `setFocus()` on a QtConsole give keyboard focus to
        # the underlying `QTextEdit` widget
        self.setFocusProxy(self._control)

        # get current running instance or create new instance
        shell = get_ipython()

        if shell is None:
            # If there is no currently running instance create an in-process
            # kernel.
            kernel_manager = QtInProcessKernelManager()
            kernel_manager.start_kernel(show_banner=False)
            kernel_manager.kernel.gui = 'qt'

            kernel_client = kernel_manager.client()
            kernel_client.start_channels()

            self.kernel_manager = kernel_manager
            self.kernel_client = kernel_client
            self.shell = kernel_manager.kernel.shell
            self.push = self.shell.push
        elif type(shell) == InProcessInteractiveShell:
            # If there is an existing running InProcessInteractiveShell
            # it is likely because multiple viewers have been launched from
            # the same process. In that case create a new kernel manager but
            # connect to the existing kernel.
            kernel_manager = QtInProcessKernelManager(kernel=shell.kernel)
            kernel_client = kernel_manager.client()
            kernel_client.start_channels()

            self.kernel_manager = kernel_manager
            self.kernel_client = kernel_client
            self.shell = kernel_manager.kernel.shell
            self.push = self.shell.push
        elif isinstance(shell, (TerminalInteractiveShell, ZMQInteractiveShell)):
            # if launching from an ipython or jupyter then adding a console is
            # not supported. Instead users should use the existing interactive
            # terminal for the same functionality.
            self.kernel_client = None
            self.kernel_manager = None
            self.shell = None
            self.push = lambda var: None

        else:
            raise ValueError(
                'ipython shell not recognized; ' f'got {type(shell)}'
            )
        self._capture()
        # Add any user variables
        user_variables = user_variables or {}
        self.push(user_variables)

        self.enable_calltips = False

        # Set stylings
        self._font_size = None
        self._update_theme(style_sheet=style_sheet)
        if font_size is not None:
            self.set_font_size(font_size)

        # TODO: Try to get console from jupyter to run without a shift click
        # self.execute_on_complete_input = True

    @property
    def font_size(self):
        """Font size in points, or None if using the default."""
        return self._font_size

    def set_font_size(self, font_size):
        """Set the console font size in points.

        Parameters
        ----------
        font_size : int
            Positive font size in points. Larger values can improve
            readability/accessibility.
        """
        if isinstance(font_size, bool) or not isinstance(font_size, (int, float)):
            raise TypeError("font_size must be a positive number")
        if font_size <= 0:
            raise ValueError("font_size must be positive")
        self._font_size = font_size
        font = self.font()
        font.setPointSize(int(round(font_size)))
        self.setFont(font)
        controls = (
            getattr(self, "_control", None),
            getattr(self, "_page_control", None),
        )
        for control in controls:
            if control is not None:
                control.setFont(font)

    def _in_napari(self, n: int, frame: FrameType):
        """
        Predicates that return Wether we are in napari by looking
        at:
            1) the frames modules names:
            2) the min_depth
        """
        # in-n-out is used in napari for dependency injection.
        if n <= self.min_depth:
            return True
        for pref in _PREF_LIST:
            if frame.f_globals.get("__name__", "").startswith(pref):
                return True
        return False

    def _capture(self):
        """
        Capture variable from first enclosing scope that is not napari
        """
        with CallerFrame(self._in_napari) as c:
            if "NAPARI_EMBED" not in c.frame.f_globals:
                self.push(dict(c.namespace))

    def _update_theme(self, event=None, style_sheet=''):
        """Update the napari GUI theme."""
        from napari.utils.theme import get_theme

        # qtconsole unfortunately won't inherit the parent stylesheet
        # so it needs to be directly set when required.
        if style_sheet:
            self.style_sheet = style_sheet

        theme = get_theme(self.viewer.theme).to_rgb_dict()
        # Set syntax styling and highlighting using theme
        self.syntax_style = theme['syntax_style']
        bracket_color = QColor(*str_to_rgb(theme['highlight']))
        self._bracket_matcher.format.setBackground(bracket_color)
        if getattr(self, "_font_size", None) is not None:
            self.set_font_size(self._font_size)

    def closeEvent(self, event):
        """Clean up the integrated console in napari."""
        # Disconnect theme update
        self.viewer.events.theme.disconnect(self._update_theme)

        if self.kernel_client is not None:
            self.kernel_client.stop_channels()
        if self.kernel_manager is not None and self.kernel_manager.has_kernel:
            self.kernel_manager.shutdown_kernel()

        # RichJupyterWidget doesn't clean these up
        self._completion_widget.deleteLater()
        self._call_tip_widget.deleteLater()
        self.deleteLater()
        event.accept()
