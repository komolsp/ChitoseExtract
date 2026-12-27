import logging
from logging import handlers

default_formatter: logging.Formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')


class SafeRotatingFileHandler(handlers.RotatingFileHandler):
    """Windows 下多进程/日志被占用时，轮转失败不应导致程序崩溃。"""

    def doRollover(self):
        try:
            super().doRollover()
        except OSError:
            pass

    def emit(self, record):
        try:
            super().emit(record)
        except OSError:
            pass


def _has_handler(logger: logging.Logger, handler_type) -> bool:
    return any(isinstance(handler, handler_type) for handler in logger.handlers)


class Pk_logger(object):
    def __init__(self, name: str, file: str = None):
        self.name = name
        self.__logger = logging.getLogger(name=name)
        self.__logger.setLevel(logging.DEBUG)
        self.__logger.propagate = False

        if file and not _has_handler(self.__logger, SafeRotatingFileHandler):
            file_handler = SafeRotatingFileHandler(file, 'a', 1240 * 1240 * 5, 3, encoding='utf-8')
            file_handler.setFormatter(default_formatter)
            self.__logger.addHandler(file_handler)

    def get_logger(self):
        return self.__logger
