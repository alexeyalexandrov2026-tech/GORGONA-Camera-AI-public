"""A second monitor must refuse to start against the same data directory.

Two live instances share one event database, so every detection lands twice and each opens its
own NVR login. This was observed in the field before the guard existed.
"""
import os

import pytest

from gorgona.service.single_instance import AlreadyRunningError, SingleInstance


def test_second_instance_is_refused(tmp_path):
    with SingleInstance(tmp_path), pytest.raises(AlreadyRunningError):
        SingleInstance(tmp_path).acquire()


def test_lock_is_released_on_exit(tmp_path):
    with SingleInstance(tmp_path):
        pass
    # The very same directory must be lockable again once the first holder let go.
    with SingleInstance(tmp_path):
        pass


def test_error_names_the_owning_pid(tmp_path):
    with SingleInstance(tmp_path), pytest.raises(AlreadyRunningError, match=str(os.getpid())):
        SingleInstance(tmp_path).acquire()


def test_separate_data_dirs_do_not_collide(tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    with SingleInstance(a), SingleInstance(b):
        pass


def test_release_is_idempotent(tmp_path):
    guard = SingleInstance(tmp_path)
    guard.acquire()
    guard.release()
    guard.release()  # must not raise on a lock we no longer hold
