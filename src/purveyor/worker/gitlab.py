"""
Find the projects of a GitLab server, and read each of them with git.

Its API only lists the projects. That is why the token needs the scopes
``read_api`` and ``read_repository``.
"""

import ssl
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field

from purveyor.sources.settings import GitLabSettings
from purveyor.worker.git import Login, Repository, Trust, find_repository
from purveyor.worker.reading import (
    Found,
    Report,
    Selection,
    SourceError,
    problem,
)
from purveyor.worker.requests import UnreachableError, request

_LISTING = {
    "archived": "false",
    "include_subgroups": "true",
    "with_shared": "false",
    "order_by": "id",
    "per_page": "100",
}


#: A page of projects has a few hundred kilobytes.
_ANSWER_BYTES = 10 * 1024 * 1024
#: More pages mean a group that is far too large, or a server that never ends.
_MOST_PAGES = 100


class _Project(BaseModel):
    id: int
    path_with_namespace: Annotated[str, Field(max_length=2000)]
    default_branch: str | None = None
    archived: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class GitLabReader:
    """
    Reads groups with their subgroups, and single projects.
    """

    settings: GitLabSettings
    login: Login | None
    trust: Trust
    certificates: ssl.SSLContext
    most_projects: int
    megabytes: int

    def collections(
        self, selection: Selection, report: Report, folder: Path
    ) -> Iterator[Found]:
        """
        Yield the projects. One that can't be read doesn't stop the others.
        """
        for project in self._projects(report):
            path = project.path_with_namespace
            with tempfile.TemporaryDirectory(dir=folder) as own:
                try:
                    found = find_repository(
                        Repository(
                            url=f"{self.settings.url}/{path}.git",
                            ref=self.settings.ref or project.default_branch,
                            login=self.login,
                            trust=self.trust,
                            megabytes=self.megabytes,
                        ),
                        key=str(project.id),
                        name=path,
                        path=self.settings.path,
                        web=f"{self.settings.url}/{path}/-/blob",
                        selection=selection,
                        folder=Path(own),
                        path_expected=False,
                    )
                except SourceError as error:
                    self._note(error, path, report)
                    continue
                yield found

    def _note(self, error: SourceError, path: str, report: Report) -> None:
        code = error.problem.code
        text = f"{error.problem.subject} {error.problem.message}".strip()
        named = SourceError(code, text, path)
        if code == "ref_missing":
            # A clear answer: the project has nothing to offer there.
            report.problems.append(named.problem)
        else:
            report.missing(named)

    def _projects(self, report: Report) -> list[_Project]:
        token = self.login.token if self.login else ""
        found: dict[int, _Project] = {}
        with httpx.Client(
            base_url=f"{self.settings.url}/api/v4/",
            headers={"Accept-Encoding": "identity"}
            | ({"PRIVATE-TOKEN": token} if token else {}),
            verify=self.certificates,
            timeout=30,
        ) as client:
            api = _Api(client, self.most_projects)
            for group in self.settings.groups:
                try:
                    projects = api.group(group)
                except _MissingError as error:
                    report.missing(error)
                    continue
                found |= {project.id: project for project in projects}
            for path in self.settings.projects:
                try:
                    project = api.project(path)
                except _MissingError as error:
                    report.missing(error)
                    continue
                found[project.id] = project
                if project.path_with_namespace.lower() != path.lower():
                    text = f"the project is now {project.path_with_namespace}"
                    report.problems.append(
                        problem("project_renamed", text, path)
                    )
        # An empty repository has no default branch.
        return sorted(
            (p for p in found.values() if p.default_branch and not p.archived),
            key=lambda project: project.path_with_namespace,
        )


class _MissingError(SourceError):
    """
    One group or project can't be found; the others may be fine.
    """


@dataclass(frozen=True, slots=True)
class _Api:
    client: httpx.Client
    most: int

    def group(self, group: str) -> list[_Project]:
        """
        Return all projects of a group and its subgroups.
        """
        found: list[_Project] = []
        page = "1"
        for _ in range(_MOST_PAGES):
            answer = self._get(
                f"groups/{quote(group, safe='')}/projects",
                group,
                **_LISTING,
                page=page,
            )
            found += self._parse(answer, group, many=True)
            if sum(p.default_branch is not None for p in found) > self.most:
                raise SourceError(
                    "too_many_projects",
                    f"more than {self.most} projects",
                    group,
                )
            page = answer.headers.get("X-Next-Page", "")
            if not page:
                return found
        raise SourceError(
            "too_many_projects", f"more than {_MOST_PAGES} pages", group
        )

    def project(self, path: str) -> _Project:
        """
        Return one project.
        """
        answer = self._get(f"projects/{quote(path, safe='')}", path)
        return self._parse(answer, path, many=False)[0]

    def _get(self, url: str, subject: str, **query: str) -> httpx.Response:
        try:
            answer = request(
                self.client,
                "GET",
                url,
                params=query,
                most_bytes=_ANSWER_BYTES,
            )
        except UnreachableError as error:
            raise SourceError(
                "gitlab_unavailable", f"GitLab does not answer: {error}"
            ) from error
        if answer.status_code in {401, 403}:
            raise SourceError(
                "access_denied",
                "GitLab refuses the token; it needs the scopes read_api and "
                "read_repository",
                subject,
            )
        if answer.status_code == 404:
            raise _MissingError(
                "not_found",
                "GitLab doesn't know it, or hides it from this token",
                subject,
            )
        if not answer.is_success:
            raise SourceError(
                "gitlab_unavailable",
                f"GitLab answers with status {answer.status_code}",
                subject,
            )
        return answer

    def _parse(
        self, answer: httpx.Response, subject: str, *, many: bool
    ) -> list[_Project]:
        try:
            data: Any = answer.json()
            return [
                _Project.model_validate(item)
                for item in (data if many else [data])
            ]
        except (ValueError, TypeError) as error:
            raise SourceError(
                "gitlab_unavailable",
                "this answer does not come from GitLab",
                subject,
            ) from error
