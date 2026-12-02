"""Playlist items whose video is deleted or private come back from the YouTube API
with status.privacyStatus 'privacyStatusUnspecified'. One such item used to raise
ValueError in Video.from_playlist_item, which failed the whole playlist load."""
from yanger.models import PrivacyStatus, Video


def _item(privacy):
    return {
        "id": "PLI1",
        "snippet": {"title": "Deleted video", "position": 3, "playlistId": "PL1",
                    "resourceId": {"videoId": "dQw4w9WgXcQ"}},
        "status": {"privacyStatus": privacy},
    }


def test_unspecified_privacy_parses_and_keeps_its_value():
    video = Video.from_playlist_item(_item("privacyStatusUnspecified"))
    assert video.privacy_status is PrivacyStatus.UNSPECIFIED
    assert video.privacy_status.value == "privacyStatusUnspecified"
    assert video.id == "dQw4w9WgXcQ"


def test_known_privacy_values_still_parse():
    for value in ("public", "private", "unlisted"):
        assert Video.from_playlist_item(_item(value)).privacy_status.value == value
