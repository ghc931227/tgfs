import pytest

from asgidav.app import extract_path_from_destination, parse_range_header, split_path


class TestAppHelpers:
    def test_split_path_root(self):
        parent, name = split_path("/")
        assert parent == "/"
        assert name == ""

    def test_split_path_single_level(self):
        parent, name = split_path("/test")
        assert parent == "/"
        assert name == "test"

    def test_split_path_multiple_levels(self):
        parent, name = split_path("/path/to/file.txt")
        assert parent == "path/to"
        assert name == "file.txt"

    def test_split_path_trailing_slash(self):
        parent, name = split_path("/path/to/folder/")
        assert parent == "path/to"
        assert name == "folder"

    def test_extract_path_from_destination_http(self):
        url = "http://example.com/webdav/path/to/file.txt"
        result = extract_path_from_destination(url)
        assert result == "/webdav/path/to/file.txt"

    def test_extract_path_from_destination_https(self):
        url = "https://example.com/webdav/path/to/file.txt"
        result = extract_path_from_destination(url)
        assert result == "/webdav/path/to/file.txt"

    def test_extract_path_from_destination_path_only(self):
        path = "/webdav/path/to/file.txt"
        result = extract_path_from_destination(path)
        assert result == "/webdav/path/to/file.txt"

    def test_extract_path_from_destination_encoded(self):
        path = "/webdav/path%20with%20spaces/file.txt"
        result = extract_path_from_destination(path)
        assert result == "/webdav/path with spaces/file.txt"


class TestParseRangeHeader:
    CONTENT_LENGTH = 100

    def test_valid_full_open_range(self):
        assert parse_range_header("bytes=0-", self.CONTENT_LENGTH) == (0, 100)

    def test_valid_closed_range(self):
        # end is inclusive in the header, exclusive in the result
        assert parse_range_header("bytes=0-1", self.CONTENT_LENGTH) == (0, 2)

    def test_valid_suffix_range(self):
        assert parse_range_header("bytes=-10", self.CONTENT_LENGTH) == (90, 100)

    def test_range_clamped_to_content_length(self):
        assert parse_range_header("bytes=50-200", self.CONTENT_LENGTH) == (50, 100)

    def test_multiple_ranges_ignored(self):
        # unsupported multi-range -> header ignored (None), not an error
        assert parse_range_header("bytes=0-1,3-4", self.CONTENT_LENGTH) is None

    def test_unsupported_unit_ignored(self):
        assert parse_range_header("items=0-5", self.CONTENT_LENGTH) is None

    def test_non_integer_offsets_ignored(self):
        assert parse_range_header("bytes=abc-", self.CONTENT_LENGTH) is None
        assert parse_range_header("bytes=5-xyz", self.CONTENT_LENGTH) is None

    def test_invalid_suffix_ignored(self):
        assert parse_range_header("bytes=-0", self.CONTENT_LENGTH) is None

    def test_unsatisfiable_range_raises(self):
        with pytest.raises(ValueError, match="Unsatisfiable"):
            parse_range_header("bytes=100-", self.CONTENT_LENGTH)

    def test_empty_begin_greater_than_end_raises(self):
        with pytest.raises(ValueError, match="Unsatisfiable"):
            parse_range_header("bytes=5-4", self.CONTENT_LENGTH)
