import ntpath
import os
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterable, Iterator


class UnsafeWriteDestinationError(PermissionError):
    pass


_additional_protected_roots: ContextVar[tuple[Path, ...]] = ContextVar(
    "additional_protected_roots",
    default=(),
)


def _absolute_path(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path.expanduser())))


def _is_reparse_point(path: Path) -> bool:
    try:
        details = path.lstat()
    except FileNotFoundError:
        return False
    attributes = getattr(details, "st_file_attributes", 0)
    reparse_attribute = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(details.st_mode) or bool(attributes & reparse_attribute)


def _assert_no_reparse_components(path: Path) -> None:
    for component in (path, *path.parents):
        if _is_reparse_point(component):
            raise UnsafeWriteDestinationError(
                f"Write destination traverses a symbolic link or reparse point: {component}"
            )


def _is_within(first: Path, second: Path) -> bool:
    try:
        first.relative_to(second)
        return True
    except ValueError:
        return False


def _windows_final_path(path: Path) -> str:
    import ctypes
    from ctypes import wintypes

    create_file = ctypes.windll.kernel32.CreateFileW
    create_file.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create_file.restype = wintypes.HANDLE
    get_final_path = ctypes.windll.kernel32.GetFinalPathNameByHandleW
    get_final_path.argtypes = (
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    )
    get_final_path.restype = wintypes.DWORD
    close_handle = ctypes.windll.kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL

    invalid_handle = wintypes.HANDLE(-1).value
    handle = create_file(
        str(path),
        0,
        0x1 | 0x2 | 0x4,
        None,
        3,
        0x02000000,
        None,
    )
    if not handle or handle == invalid_handle:
        raise UnsafeWriteDestinationError(
            "Unable to identify the physical write destination."
        )
    try:
        buffer = ctypes.create_unicode_buffer(32768)
        length = get_final_path(handle, buffer, len(buffer), 1)
        if not length or length >= len(buffer):
            raise UnsafeWriteDestinationError(
                "Unable to identify the physical write destination."
            )
        return buffer.value
    finally:
        close_handle(handle)


def _physical_path(path: Path) -> str:
    if os.name != "nt":
        return str(path)

    missing_parts: list[str] = []
    existing = path
    while not os.path.lexists(existing):
        parent = existing.parent
        if parent == existing:
            raise UnsafeWriteDestinationError(
                "Unable to identify the physical write destination."
            )
        missing_parts.append(existing.name)
        existing = parent

    try:
        canonical = _windows_final_path(existing)
    except (AttributeError, OSError) as exc:
        raise UnsafeWriteDestinationError(
            "Unable to identify the physical write destination."
        ) from exc
    return ntpath.join(canonical, *reversed(missing_parts))


def _is_within_physical_path(first: str, second: str) -> bool:
    if os.name != "nt":
        return _is_within(Path(first), Path(second))
    first = ntpath.normcase(ntpath.normpath(first))
    second = ntpath.normcase(ntpath.normpath(second))
    try:
        return ntpath.commonpath((first, second)) == second
    except ValueError:
        return False


def _configured_roots() -> list[Path]:
    from api.core import config

    roots = [
        config.configured_account_root(),
        config.ACCOUNT_ROOT,
        *config.source_roots(),
        *_additional_protected_roots.get(),
    ]
    resolved: list[Path] = []
    for root in roots:
        try:
            candidate = _absolute_path(Path(root)).resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise UnsafeWriteDestinationError(
                "Unable to resolve configured protected source roots."
            ) from exc
        if candidate not in resolved:
            resolved.append(candidate)
    return resolved


@contextmanager
def protect_paths(paths: Iterable[Path]) -> Iterator[None]:
    token = _additional_protected_roots.set(
        (*_additional_protected_roots.get(), *(Path(path) for path in paths))
    )
    try:
        yield
    finally:
        _additional_protected_roots.reset(token)


def validate_write_destination(
    destination: Path,
    *,
    allow_protected_descendants: bool = False,
) -> Path:
    unresolved = _absolute_path(Path(destination))
    _assert_no_reparse_components(unresolved)
    try:
        resolved = unresolved.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise UnsafeWriteDestinationError(
            "Unable to resolve write destination safely."
        ) from exc

    protected_roots = _configured_roots()
    physical_destination = _physical_path(resolved)
    for root in protected_roots:
        physical_root = _physical_path(root)
        if (
            _is_within(resolved, root)
            or _is_within_physical_path(physical_destination, physical_root)
            or (
                not allow_protected_descendants
                and (
                    _is_within(root, resolved)
                    or _is_within_physical_path(physical_root, physical_destination)
                )
            )
        ):
            raise UnsafeWriteDestinationError(
                "Write destination overlaps a configured Rocket U2 account or source root."
            )

    try:
        details = resolved.stat()
    except FileNotFoundError:
        return resolved
    except OSError as exc:
        raise UnsafeWriteDestinationError(
            "Unable to inspect write destination safely."
        ) from exc

    if stat.S_ISREG(details.st_mode):
        link_count = getattr(details, "st_nlink", None)
        if link_count is None or link_count > 1:
            raise UnsafeWriteDestinationError(
                "Write destination has unverified or multiple physical links."
            )
    return resolved
