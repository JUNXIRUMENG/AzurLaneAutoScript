import re
import time

from module.config.server import VALID_CHANNEL_PACKAGE
from module.device.method.adb import Adb
from module.logger import logger

UI_DUMP_PATH = '/sdcard/alas_float_ball.xml'
# Size of a float ball window, in pixels. Anything bigger is a normal dialog.
BALL_SIZE = (20, 200)
# Drop the ball at the bottom middle, where most SDKs show the "drag here to close" hint.
DROP_RATIO = (0.5, 0.86)
# The close button of the dialog, usually "关闭" / "坚持关闭" / "残忍拒绝"
CLOSE_KEYWORD = '关闭'
# The ball sometimes turns into an ad, which has to be closed before dragging
AD_KEYWORDS = ('跳过', '关闭广告')
COUNTDOWN_RE = re.compile(r'^\d+\s*[sS秒]')

WINDOW_BLOCK = re.compile(r'^  Window #\d+ Window\{', re.M)
FRAME_RE = re.compile(r'mFrame=\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]')
PACKAGE_RE = re.compile(r'\bpackage=(\S+)')
VISIBLE_RE = re.compile(r'^\s+isVisible=(\w+)', re.M)
BOUNDS_RE = re.compile(r'bounds="\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]"')
NODE_RE = re.compile(r'<node\b[^>]*/>')
TEXT_RE = re.compile(r'\btext="([^"]*)"')
DESC_RE = re.compile(r'content-desc="([^"]*)"')
CLICKABLE_RE = re.compile(r'\bclickable="(\w+)"')


class FloatBall(Adb):
    """
    Close the float ball of third party game clients.

    Channel clients (see VALID_CHANNEL_PACKAGE) ship a SDK float ball, it is an
    APPLICATION_PANEL window created by the game process itself, so its position can be
    read from `dumpsys window windows` instead of image recognition. Long press then drag
    it to the bottom of the screen, a dialog shows up, click the button with "关闭".

    The ball only shows up after the game is restarted, so it is handled once in
    `LoginHandler._handle_app_login()`, not before every task.
    """

    float_ball_screen = None

    @property
    def float_ball_enabled(self):
        """
        Only channel clients have a float ball, and the user may turn it off anyway.
        """
        try:
            if not self.config.FloatBallClean_Enable:
                return False
        except AttributeError:
            pass
        return self.package in VALID_CHANNEL_PACKAGE

    def float_ball_windows(self):
        """
        Returns:
            list[tuple]: [(frame, visible, package), ...], frame is (l, t, r, b)
        """
        text = self.adb_shell(['dumpsys', 'window', 'windows'], timeout=20)
        if not isinstance(text, str):
            text = text.decode('utf-8', 'ignore')

        windows = []
        for block in WINDOW_BLOCK.split(text)[1:]:
            frame = FRAME_RE.search(block)
            if not frame:
                continue
            l, t, r, b = [int(x) for x in frame.groups()]
            if r <= l or b <= t:
                continue
            package = PACKAGE_RE.search(block)
            visible = VISIBLE_RE.search(block)
            windows.append((
                (l, t, r, b),
                bool(visible) and visible.group(1) == 'true',
                package.group(1) if package else '',
            ))
        return windows

    def float_ball_find(self):
        """
        Returns:
            tuple | None: (l, t, r, b) of the float ball, None if not found.
        """
        windows = self.float_ball_windows()
        if not windows:
            return None
        # The biggest window is the game, more reliable than `wm size`,
        # which reports the portrait size while the game runs in landscape.
        frame = max(windows, key=lambda w: (w[0][2] - w[0][0]) * (w[0][3] - w[0][1]))[0]
        self.float_ball_screen = (frame[2] - frame[0], frame[3] - frame[1])

        for frame, visible, package in windows:
            if not visible or package != self.package:
                continue
            width, height = frame[2] - frame[0], frame[3] - frame[1]
            if BALL_SIZE[0] <= width <= BALL_SIZE[1] and BALL_SIZE[0] <= height <= BALL_SIZE[1]:
                return frame
        return None

    def float_ball_nodes(self):
        """
        Dump the UI and return all nodes that have a text or a content description.

        Returns:
            list[dict]: [{'text': str, 'desc': str, 'clickable': bool, 'center': (x, y)}, ...]
        """
        self.adb_shell(['uiautomator', 'dump', UI_DUMP_PATH], timeout=30)
        xml = self.adb_shell(['cat', UI_DUMP_PATH], timeout=15)
        if not isinstance(xml, str):
            xml = xml.decode('utf-8', 'ignore')

        nodes = []
        for tag in NODE_RE.findall(xml):
            bounds = BOUNDS_RE.search(tag)
            if not bounds:
                continue
            text = TEXT_RE.search(tag)
            desc = DESC_RE.search(tag)
            clickable = CLICKABLE_RE.search(tag)
            l, t, r, b = [int(x) for x in bounds.groups()]
            nodes.append({
                'text': text.group(1) if text else '',
                'desc': desc.group(1) if desc else '',
                'clickable': bool(clickable) and clickable.group(1) == 'true',
                'center': ((l + r) // 2, (t + b) // 2),
            })
        return nodes

    def float_ball_click(self, nodes, label):
        x, y = nodes['center']
        name = nodes['text'] or nodes['desc']
        logger.info(f'Float ball: click "{name}" at ({x}, {y}) [{label}]')
        self.adb_shell(['input', 'tap', x, y], timeout=20)
        time.sleep(1)

    def float_ball_close_ads(self, frame):
        """
        Some clients turn the ball into an ad, which has to be closed before the ball
        can be dragged: a "跳过" / "关闭广告" button, or a "5s" countdown that closes
        itself.

        Args:
            frame (tuple): (l, t, r, b) of the ball, a bare "关闭" is only clicked
                near the ball, other "关闭" buttons belong to the game itself.

        Returns:
            bool: True if an ad was found.
        """
        nodes = self.float_ball_nodes()
        for node in nodes:
            if not node['clickable']:
                continue
            name = node['text'] + node['desc']
            if any(keyword in name for keyword in AD_KEYWORDS):
                self.float_ball_click(node, 'ad')
                return True

        x, y = (frame[0] + frame[2]) // 2, (frame[1] + frame[3]) // 2
        for node in nodes:
            if not node['clickable']:
                continue
            if (node['text'] + node['desc']).strip() not in ('关闭', '×', 'X', 'x'):
                continue
            cx, cy = node['center']
            if abs(cx - x) < 200 and abs(cy - y) < 200:
                self.float_ball_click(node, 'ad')
                return True

        # A countdown ad closes itself, just wait for it
        for node in nodes:
            if COUNTDOWN_RE.match(node['text'].strip()):
                logger.info(f'Float ball: ad countdown "{node["text"]}", wait')
                time.sleep(5)
                return True
        return False

    def float_ball_close_buttons(self):
        """
        Find the buttons of the close dialog by the keyword "关闭".
        Title like "确定要关闭悬浮球" is not clickable and is filtered out.

        Returns:
            list[dict]: the most likely button first.
        """
        buttons = [
            n for n in self.float_ball_nodes()
            if n['clickable'] and CLOSE_KEYWORD in (n['text'] + n['desc'])
        ]
        # "关闭" / "坚持关闭" are buttons, longer texts are dialogs titles
        buttons.sort(key=lambda n: len(n['text']))
        return buttons

    def float_ball_dismiss(self, wait=0, retry=3):
        """
        Close the float ball if it is on screen. Never raises, safe to call anywhere.

        Args:
            wait (int): Seconds to wait for the ball, it shows up a few seconds
                after the game is started.
            retry (int): Try again when the ball is still there, an ad may have
                shown up in the middle.

        Returns:
            bool: True if a float ball was found and closed.
        """
        try:
            timer = time.time() + wait
            while 1:
                self.float_ball_screen = None
                frame = self.float_ball_find()
                if frame:
                    break
                if time.time() > timer:
                    if wait:
                        logger.info('Float ball: not found')
                    return False
                time.sleep(1)

            logger.info(f'Float ball: found {frame}')
            for _ in range(retry):
                # An ad on top of the ball must be closed first
                if self.float_ball_close_ads(frame):
                    self.float_ball_screen = None
                    frame = self.float_ball_find()
                    if not frame:
                        logger.info('Float ball: closed with the ad')
                        return True

                l, t, r, b = frame
                width, height = self.float_ball_screen
                # A ball sticking to the edge is half outside, press the visible part
                x1 = (max(l, 0) + min(r, width)) // 2
                y1 = (max(t, 0) + min(b, height)) // 2
                x2, y2 = int(width * DROP_RATIO[0]), int(height * DROP_RATIO[1])
                logger.info(f'Float ball: drag ({x1}, {y1}) -> ({x2}, {y2})')
                self.adb_shell(['input', 'swipe', x1, y1, x2, y2, 1500], timeout=20)
                time.sleep(1)

                for button in self.float_ball_close_buttons()[:2]:
                    self.float_ball_click(button, 'close')
                    self.float_ball_screen = None
                    if self.float_ball_find() is None:
                        logger.info('Float ball: closed')
                        return True

                self.float_ball_screen = None
                frame = self.float_ball_find()
                if not frame:
                    logger.info('Float ball: closed')
                    return True
                logger.warning(f'Float ball: still on screen {frame}')
                time.sleep(2)

            logger.warning(f'Float ball: failed, clickable: {self.float_ball_texts()}')
            return False
        except Exception as e:
            logger.warning(f'Float ball: {e}')
            return False

    def float_ball_texts(self):
        """
        For debugging, list what is on screen when the ball cannot be closed.
        """
        try:
            return [
                f'{n["text"] or n["desc"]}{n["center"]}'
                for n in self.float_ball_nodes() if n['clickable']
            ][:10]
        except Exception:
            return []

    def float_ball_dismiss_if_enabled(self):
        """
        Same as float_ball_dismiss() but skipped for official clients and when the
        feature is turned off, so it is safe to call at the start of every task.
        """
        if not self.float_ball_enabled:
            return False
        return self.float_ball_dismiss()

    def float_ball_clean(self):
        """
        Entry of the tool page. Same as float_ball_dismiss().
        """
        return self.float_ball_dismiss(wait=15)
