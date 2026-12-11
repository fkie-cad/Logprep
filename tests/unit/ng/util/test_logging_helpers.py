# pylint: disable=missing-docstring

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor

from logprep.ng.util.logging_helpers import inject_task_names_in_log_records


def _make_record() -> logging.LogRecord:
    return logging.getLogger("test").makeRecord("name", logging.INFO, "fn", 1, "msg", (), None)


class TestInjectTaskNamesInLogRecords:
    async def test_sets_name_of_current_task(self):
        with inject_task_names_in_log_records():
            asyncio.current_task().set_name("my_task")
            assert _make_record().task_name == "my_task"

    def test_sets_none_outside_of_event_loop(self):
        with inject_task_names_in_log_records():
            assert _make_record().task_name is None

    async def test_sets_none_in_thread_without_event_loop(self):
        with inject_task_names_in_log_records():
            with ThreadPoolExecutor(max_workers=1) as executor:
                record = await asyncio.get_running_loop().run_in_executor(executor, _make_record)
        assert record.task_name is None
