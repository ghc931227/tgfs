from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Self

from tgfs.errors import FileOrDirectoryAlreadyExists, FileOrDirectoryDoesNotExist
from tgfs.utils.time import FIRST_DAY_OF_EPOCH, ts

from .common import validate_name
from .serialized import TGFSDirectorySerialized


@dataclass
class TGFSFileRef:
    message_id: int
    name: str
    location: "TGFSDirectory" = field(repr=False)

    def to_dict(self) -> dict:
        return dict(
            type="FR",
            messageId=self.message_id,
            name=self.name,
        )

    def delete(self) -> None:
        self.location.delete_file_ref(self)


@dataclass
class TGFSDirectory:
    name: str
    parent: Optional["TGFSDirectory"]
    children: list["TGFSDirectory"] = field(default_factory=list)
    files: list[TGFSFileRef] = field(default_factory=list)

    def __post_init__(self):
        validate_name(self.name)

    @property
    def created_at_timestamp(self) -> int:
        return ts(FIRST_DAY_OF_EPOCH)

    def to_dict(self) -> dict:
        return dict(
            type="D",
            name=self.name,
            children=[child.to_dict() for child in self.children],
            files=[file.to_dict() for file in self.files],
        )

    @staticmethod
    def from_dict(
        data: TGFSDirectorySerialized, parent: Optional["TGFSDirectory"] = None
    ) -> "TGFSDirectory":
        d = TGFSDirectory(
            name=data["name"],
            parent=parent,
            children=[],
            files=[],
        )

        d.files = [
            TGFSFileRef(message_id=file["messageId"], name=file["name"], location=d)
            for file in data.get("files") or []
            if file.get("name") and file.get("messageId")
        ]

        d.children = [
            TGFSDirectory.from_dict(child, d) for child in data.get("children") or []
        ]
        return d

    def create_dir(
        self, name: str, dir_to_copy: Optional["TGFSDirectory"]
    ) -> "TGFSDirectory":
        if len(self.find_dirs([name])) > 0:
            raise FileOrDirectoryAlreadyExists(name)

        child = TGFSDirectory(name=name, parent=self)

        if dir_to_copy:
            # 深拷贝: 不能直接复用源目录的 children/files 列表,
            # 否则后续对副本的增删会污染源目录, 且文件引用的 location
            # 会错误地指向源目录。
            child.files = [
                TGFSFileRef(message_id=f.message_id, name=f.name, location=child)
                for f in dir_to_copy.files
            ]
            child.children = [c._clone_under(child) for c in dir_to_copy.children]

        self.children.append(child)
        return child

    def _clone_under(self, parent: "TGFSDirectory") -> "TGFSDirectory":
        """Recursively clone this directory (and its contents) under `parent`."""
        d = TGFSDirectory(name=self.name, parent=parent)
        d.files = [
            TGFSFileRef(message_id=f.message_id, name=f.name, location=d)
            for f in self.files
        ]
        d.children = [c._clone_under(d) for c in self.children]
        return d

    @classmethod
    def root_dir(cls) -> Self:
        return cls(name="root", parent=None)

    def find_dirs(self, names: Iterable[str] = tuple()) -> List["TGFSDirectory"]:
        if not names:
            return self.children
        # 本地部署补丁: 名字集合只建一次, 不要在推导式里对每个子目录重建 frozenset
        wanted = frozenset(names)
        return [child for child in self.children if child.name in wanted]

    def find_dir(self, name: str) -> "TGFSDirectory":
        dirs = self.find_dirs([name])
        if not dirs:
            raise FileOrDirectoryDoesNotExist(name)
        return dirs[0]

    def find_files(self, names: Iterable[str] = tuple()) -> List[TGFSFileRef]:
        if not names:
            return self.files
        wanted = frozenset(names)
        return [file for file in self.files if file.name in wanted]

    def find_file(self, name: str) -> TGFSFileRef:
        files = self.find_files([name])
        if not files:
            raise FileOrDirectoryDoesNotExist(name)
        return files[0]

    def create_file_ref(self, name: str, fd_message_id: int) -> TGFSFileRef:
        if self.find_files([name]):
            raise FileOrDirectoryAlreadyExists(name)

        fr = TGFSFileRef(
            message_id=fd_message_id,
            name=name,
            location=self,
        )
        self.files.append(fr)
        return fr

    def delete_file_ref(self, fr: TGFSFileRef) -> None:
        self.files.remove(fr)

    def delete(self) -> None:
        if self.parent:
            self.parent.children.remove(self)
        else:
            # root directory, just clear its contents
            self.children.clear()
            self.files.clear()

    @property
    def absolute_path(self) -> str:
        if self.parent is None:
            return ""
        return (
            f"{self.parent.absolute_path}/{self.name}"
            if self.name
            else self.parent.absolute_path
        )
