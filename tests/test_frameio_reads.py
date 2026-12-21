"""Frame.io reads and the briefing feed on a fake Frame.io API and fake Media locations. No real client data."""

from datetime import datetime, timezone
from typing import Any
import unittest

from t6.integrations.frameio import (
    Approvals,
    BriefingFeed,
    Comments,
    CreateProjectFolders,
    FrameioProjects,
    ShareLinks,
    SignInRequired,
    Versions,
)
from t6.integrations.frameio.api import RATE_LIMIT_TRIES, FrameioApi, FrameioError
from t6.integrations.frameio.model import Approval, BriefingShow, Comment, FileLocation, FrameioProject, ShareLink, Version, decode
from t6.integrations.frameio.reads import FrameioReads
from t6.integrations.frameio.testing import FakeFrameio, StaticTokens
from t6.deliverables.media_links import MediaLink
from t6.testing import StaticMediaLinks

NOW = datetime(2026, 11, 8, 8, 0, tzinfo=timezone.utc)
SINCE = datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
BEFORE, AFTER = "2026-10-30T10:00:00Z", "2026-11-03T10:00:00Z"


class ReadsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.frameio = FakeFrameio()
        self.tokens = StaticTokens()
        self.waits: list[float] = []
        self.api = FrameioApi(self.tokens, self.frameio.fetch, self.waits.append)
        self.links = StaticMediaLinks()
        self.reads = FrameioReads(self.api, self.links, now=lambda: NOW)


class ReadTests(ReadsTestCase):
    def test_projects_are_typed_and_every_page_is_read(self) -> None:
        for number in range(1, 6):
            self.frameio.add_project(f"fp{number}", f"Example Show {number}")
        projects = decode(FrameioProjects, self.reads(FrameioProjects()))
        self.assertEqual([project.id for project in projects], ["fp1", "fp2", "fp3", "fp4", "fp5"])
        self.assertIsInstance(projects[0], FrameioProject)
        self.assertEqual(projects[0].name, "Example Show 1")
        self.assertEqual(projects[0].updated_at, datetime(2026, 11, 1, tzinfo=timezone.utc))

    def test_share_links_are_typed_and_know_whether_they_are_live(self) -> None:
        self.frameio.add_project("fp1", "Example Show")
        self.frameio.add_share("fp1", "s-live", "Cut 1", last_viewed_at=AFTER)
        self.frameio.add_share("fp1", "s-off", "Cut 2", enabled=False)
        self.frameio.add_share("fp1", "s-expired", "Cut 3", expiration="2026-11-08T07:59:59Z")
        self.frameio.add_share("fp1", "s-expiring", "Cut 4", expiration="2026-11-08T08:00:01Z")
        links = decode(ShareLinks, self.reads(ShareLinks(frameio_project_id="fp1")))
        self.assertIsInstance(links[0], ShareLink)
        self.assertEqual(links[0].url, "https://f.io/s-live")
        self.assertEqual(links[0].frameio_project_id, "fp1")
        self.assertEqual(links[0].last_viewed_at, datetime(2026, 11, 3, 10, tzinfo=timezone.utc))
        self.assertEqual({link.id: link.live(NOW) for link in links},
                         {"s-live": True, "s-off": False, "s-expired": False, "s-expiring": True})

    def test_comments_are_typed(self) -> None:
        self.frameio.add_file("f1", "cut-v1.mov")
        self.frameio.add_comment("f1", "c1", "Trim the open.")
        self.frameio.add_comment("f1", "c2", "Louder here.")
        self.frameio.add_comment("f1", "c3", "Approved.")
        comments = decode(Comments, self.reads(Comments(file_id="f1")))
        self.assertEqual([comment.text for comment in comments], ["Trim the open.", "Louder here.", "Approved."])
        self.assertEqual(
            comments[0],
            Comment(id="c1", file_id="f1", text="Trim the open.", author="Reviewer One",
                    created_at=datetime(2026, 11, 2, 9, tzinfo=timezone.utc)),
        )

    def test_versions_are_the_files_of_the_stack_the_file_is_in(self) -> None:
        for number in (1, 2, 3):
            self.frameio.add_file(f"f{number}", f"cut-v{number}.mov")
        self.frameio.add_version_stack("stack-1", ["f1", "f2", "f3"])
        versions = decode(Versions, self.reads(Versions(file_id="f2")))
        self.assertEqual([version.file_id for version in versions], ["f1", "f2", "f3"])
        self.assertIsInstance(versions[0], Version)
        self.assertEqual(versions[2].name, "cut-v3.mov")

    def test_a_file_outside_a_stack_is_its_own_only_version(self) -> None:
        self.frameio.add_file("f1", "cut-v1.mov")
        versions = decode(Versions, self.reads(Versions(file_id="f1")))
        self.assertEqual([(version.file_id, version.name) for version in versions], [("f1", "cut-v1.mov")])

    def test_a_folder_asked_for_as_a_stack_may_answer_404_or_422(self) -> None:
        self.frameio.add_file("f1", "cut-v1.mov")
        for status in (422, 404):
            self.frameio.not_a_stack_status = status
            versions = decode(Versions, self.reads(Versions(file_id="f1")))
            self.assertEqual([version.file_id for version in versions], ["f1"])
            self.assertEqual(self.reads.file_location("f1"), FileLocation(folder_id="folder-1"))

    def test_approvals_are_the_files_status_field(self) -> None:
        self.frameio.add_file("f1", "cut-v1.mov")
        self.frameio.add_file("f2", "cut-v2.mov")
        self.frameio.set_status("f1", "Approved")
        self.assertEqual(
            decode(Approvals, self.reads(Approvals(file_id="f1"))),
            (Approval(file_id="f1", field="Status", values=("Approved",)),),
        )
        self.assertEqual(decode(Approvals, self.reads(Approvals(file_id="f2"))), ())

    def test_an_id_cannot_name_another_route(self) -> None:
        self.frameio.add_project("fp1", "Example Show")
        with self.assertRaises(FrameioError):
            self.reads(ShareLinks(frameio_project_id="fp1/shares/../.."))
        self.assertNotIn("..", self.frameio.requests[-1].split("/"))

    def test_a_sign_in_that_sees_two_accounts_needs_the_account_named(self) -> None:
        self.frameio.accounts.append({"id": "acc-2"})
        with self.assertRaisesRegex(RuntimeError, "T6_FRAMEIO_ACCOUNT_ID"):
            self.reads(FrameioProjects())
        self.frameio.add_project("fp1", "Example Show")
        named = FrameioReads(self.api, account_id="acc-1")
        self.assertEqual(len(decode(FrameioProjects, named(FrameioProjects()))), 1)

    def test_an_answer_that_is_not_the_requests_result_does_not_decode(self) -> None:
        for value in ({"answered": "x"}, [{"name": "no id"}], [7]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                decode(FrameioProjects, value)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            decode(CreateProjectFolders, [])  # type: ignore[arg-type]


class ApiTests(ReadsTestCase):
    def test_a_refused_token_is_refreshed_once_and_the_request_tried_again(self) -> None:
        self.frameio.add_project("fp1", "Example Show")
        self.frameio.refuse_next(401)
        self.assertEqual(len(self.reads.projects()), 1)
        self.assertEqual(self.tokens.refreshes, 1)
        self.assertEqual(self.frameio.tokens_seen[:2], ["Bearer access-0", "Bearer access-1"])

    def test_a_fresh_token_that_is_refused_too_asks_for_sign_in(self) -> None:
        self.frameio.refuse_next(401, times=2)
        with self.assertRaises(SignInRequired):
            self.reads.projects()
        self.assertEqual(self.tokens.refreshes, 1)

    def test_a_rate_limit_waits_and_tries_again(self) -> None:
        self.frameio.add_project("fp1", "Example Show")
        self.frameio.refuse_next(429, {"Retry-After": "7"})
        self.frameio.refuse_next(429)
        self.assertEqual(len(self.reads.projects()), 1)
        self.assertEqual(self.waits, [7.0, 15.0])

    def test_a_rate_limit_that_does_not_lift_is_an_error_not_a_loop(self) -> None:
        self.frameio.refuse_next(429, times=RATE_LIMIT_TRIES + 1)
        with self.assertRaisesRegex(FrameioError, "429"):
            self.reads.projects()
        self.assertEqual(len(self.waits), RATE_LIMIT_TRIES)

    def api_answering(self, status: int, body: dict[str, Any], headers: dict[str, str] | None = None) -> FrameioApi:
        return FrameioApi(self.tokens, lambda url, sent: (status, headers or {}, body), self.waits.append)

    def test_a_403_keeps_the_error_code_message_and_request_id(self) -> None:
        body = {"errors": [{"code": "forbidden", "title": "Forbidden", "detail": "Missing scope"}]}
        api = self.api_answering(403, body, {"X-Request-Id": "req-1"})
        with self.assertRaises(FrameioError) as raised:
            api.get("/v4/accounts?x=1")
        text = str(raised.exception)
        self.assertEqual(raised.exception.status, 403)
        for expected in ("403", "/v4/accounts", "code=forbidden", "title=Forbidden", "detail=Missing scope", "req-1"):
            self.assertIn(expected, text)
        self.assertNotIn("x=1", text)

    def test_a_token_in_an_error_body_is_not_kept(self) -> None:
        token = ".".join(("eyJ" + "hbGciOi", "eyJ" + "zdWIiOiIx", "c2ln" + "bmF0dXJl"))
        body = {"errors": [{"detail": f"bad Bearer {token} and key {'a' * 40}"}]}
        with self.assertRaises(FrameioError) as raised:
            self.api_answering(403, body).get("/v4/accounts")
        self.assertNotIn(token, str(raised.exception))
        self.assertNotIn("a" * 40, str(raised.exception))
        self.assertNotIn("Bearer", str(raised.exception).replace("[redacted]", ""))

    def test_a_long_error_body_is_cut(self) -> None:
        with self.assertRaises(FrameioError) as raised:
            self.api_answering(404, {"message": "word " * 500}).get("/v4/accounts")
        self.assertLess(len(str(raised.exception)), 400)

    def test_a_frameio_error_names_the_status_and_no_token(self) -> None:
        self.frameio.refuse_next(500)
        with self.assertRaises(FrameioError) as raised:
            self.reads.projects()
        self.assertEqual(raised.exception.status, 500)
        self.assertNotIn("access-", str(raised.exception))


class BriefingFeedTests(ReadsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.frameio.add_project("fp1", "Example Show")
        self.frameio.add_project("fp2", "Second Show")
        self.frameio.add_project("fp3", "Quiet Show")
        self.links.add(MediaLink(id="t6m_1", owner="t6p_1", project_id="t6p_1", kind="frameio-project",
                                 ref="fp1", role="frameio-project", pages=("show-1", "old-show-1")))
        self.links.add(MediaLink(id="t6m_2", owner="t6p_2", project_id="t6p_2", kind="resolve-project",
                                 ref="fp2", role="working", pages=("show-2",)))  # another kind is not a Frame.io link

    def feed(self, since: datetime = SINCE) -> tuple[BriefingShow, ...]:
        return decode(BriefingFeed, self.reads(BriefingFeed(since=since)))

    def test_only_live_links_with_activity_after_since_are_returned_grouped_per_show(self) -> None:
        self.frameio.add_share("fp1", "s-viewed", "Cut 1", last_viewed_at=AFTER)
        self.frameio.add_share("fp1", "s-stale", "Cut 2", last_viewed_at=BEFORE)
        self.frameio.add_share("fp1", "s-never", "Cut 3")
        self.frameio.add_share("fp1", "s-off", "Cut 4", enabled=False, last_viewed_at=AFTER)
        self.frameio.add_share("fp1", "s-expired", "Cut 5", expiration="2026-11-07T00:00:00Z", last_viewed_at=AFTER)
        self.frameio.add_share("fp2", "s-commented", "Trailer")
        self.frameio.add_activity("s-commented", BEFORE)
        self.frameio.add_activity("s-commented", "2026-11-05T12:00:00Z", "comment_created")
        self.frameio.add_activity("s-commented", AFTER)
        self.frameio.add_share("fp3", "s-quiet", "Old cut", last_viewed_at=BEFORE)
        shows = self.feed()
        self.assertEqual([show.frameio_project_id for show in shows], ["fp1", "fp2"])
        first, second = shows
        self.assertEqual((first.frameio_project_name, first.project_page_ids), ("Example Show", ("show-1", "old-show-1")))
        self.assertEqual([(link.share_id, link.url) for link in first.links], [("s-viewed", "https://f.io/s-viewed")])
        self.assertEqual(second.project_page_ids, ())
        self.assertEqual([link.share_id for link in second.links], ["s-commented"])
        self.assertEqual(second.links[0].last_activity, datetime(2026, 11, 5, 12, tzinfo=timezone.utc))

    def test_activity_exactly_at_since_was_in_the_last_briefing(self) -> None:
        self.frameio.add_share("fp1", "s1", "Cut 1", last_viewed_at="2026-11-01T08:00:00Z")
        self.assertEqual(self.feed(), ())

    def test_the_feed_reads_media_locations_and_writes_nothing_to_notion(self) -> None:
        """Share links get no row and no Last Activity stamp: the link lives only in t6."""
        self.frameio.add_share("fp1", "s-viewed", "Cut 1", last_viewed_at=AFTER)
        self.frameio.add_share("fp1", "s-never", "Cut 2")
        self.frameio.add_share("fp1", "s-off", "Cut 3", enabled=False)
        self.frameio.add_share("fp2", "s-unlinked", "Trailer")
        shows = self.feed()
        self.assertEqual([(s.frameio_project_id, [l.share_id for l in s.links]) for s in shows],
                         [("fp1", ["s-viewed"])])
        self.assertEqual(self.links.calls, [("frameio-project", None)])
        self.assertEqual(sorted(name for name in dir(self.links) if name in ("ensure", "touch", "link")), [])

    def test_every_live_link_with_activity_is_reported_active(self) -> None:
        """No External Links row holds an Active box any more, so a live share is active."""
        self.frameio.add_share("fp1", "s1", "Cut 1", last_viewed_at=AFTER)
        self.frameio.add_share("fp1", "s2", "Cut 2", last_viewed_at=AFTER)
        self.assertEqual({link.share_id: link.active for link in self.feed()[0].links}, {"s1": True, "s2": True})

    def test_a_second_run_reports_the_same_links_because_activity_is_read_live(self) -> None:
        self.frameio.add_share("fp1", "s1", "Cut 1", last_viewed_at=AFTER)
        self.assertEqual(self.feed(), self.feed())

    def test_an_unlinked_frameio_project_has_no_pages(self) -> None:
        self.frameio.add_share("fp2", "s-unlinked", "Trailer", last_viewed_at=AFTER)
        (show,) = self.feed()
        self.assertEqual((show.frameio_project_id, show.project_page_ids), ("fp2", ()))

    def test_without_media_locations_the_feed_fails_and_the_reads_still_work(self) -> None:
        reads = FrameioReads(self.api, now=lambda: NOW)
        with self.assertRaisesRegex(RuntimeError, "T6_API_URL.*T6_REGISTRY_READ_SECRET"):
            reads(BriefingFeed(since=SINCE))
        self.assertEqual(len(decode(FrameioProjects, reads(FrameioProjects()))), 3)


if __name__ == "__main__":
    unittest.main()
