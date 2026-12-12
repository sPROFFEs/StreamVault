"""Metadata carried from a catalog detail page to its verified files."""
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from services.media_identity import normalized_title


class DownloadIdentity(BaseModel):
    tmdb_id: int = Field(gt=0, le=2**63 - 1)
    media_type: Literal["movie", "tv"]
    title: str = Field(min_length=1, max_length=255)
    original_title: str | None = Field(default=None, max_length=255)
    imdb_id: str | None = Field(default=None, pattern=r"^tt[0-9]{7,12}$")
    poster_path: str | None = Field(default=None, pattern=r"^/[A-Za-z0-9_-]+\.(jpg|jpeg|png|webp)$", max_length=255)
    year: int | None = Field(default=None, ge=1888, le=2200)
    season: int | None = Field(default=None, ge=0, le=999)
    episode: int | None = Field(default=None, ge=1, le=9999)

    @model_validator(mode="after")
    def validate_title_and_episode(self):
        self.title = self.title.strip()
        if not self.title:
            raise ValueError("A catalog title is required")
        if self.media_type == "tv" and (self.season is None or self.episode is None):
            raise ValueError("Series downloads require a season and episode")
        if self.media_type == "movie":
            self.season = self.episode = None
        return self

    def key(self):
        return self.media_type, self.tmdb_id, self.season, self.episode

    def files(self, entries):
        aliases = {normalized_title(title) for title in (self.title, self.original_title)} - {""}
        candidates = [entry for entry in entries if entry["identification_status"] != "extra"]
        common = self.model_dump(exclude={"season", "episode"}, exclude_none=True)
        common["media_type"] = "series" if self.media_type == "tv" else "movie"
        for entry in candidates:
            explicit_id = entry.get("tmdb_id")
            if explicit_id and explicit_id != self.tmdb_id:
                continue
            same_title = normalized_title(entry["title"]) in aliases
            if len(candidates) > 1 and not (same_title or explicit_id == self.tmdb_id):
                continue
            if self.media_type == "movie":
                season, episodes = None, []
            elif entry["season_number"] is not None and entry["episode_numbers"]:
                season, episodes = entry["season_number"], entry["episode_numbers"]
            elif len(candidates) == 1:
                season, episodes = self.season, [self.episode]
            else:
                continue
            yield entry["relative_path"], {**common, "season_number": season, "episode_numbers": episodes}
