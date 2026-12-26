import unittest

from approvalbot.http import ProtocolError, RemoteError
from approvalbot.services import DECISION_TIMEOUT, safe_artwork

from .fakes import World


class SeerrTests(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.s = self.w.services["seerr"]

    def test_pagination(self):
        for ident in range(1, 6):
            self.w.seerr.add(ident)
        self.assertEqual({p.id for p in self.s.pending()}, {"1", "2", "3", "4", "5"})
        self.assertEqual(self.s.pending_ids(), {"1", "2", "3", "4", "5"})

    def test_changes_during_pagination_fail_instead_of_dropping_rows(self):
        for ident in range(1, 6):
            self.w.seerr.add(ident)

        def remove(skip):
            if skip == 2:
                self.w.seerr.requests[0]["status"] = 2
        self.w.seerr.before_page = remove
        with self.assertRaises(ProtocolError):
            self.s.pending_ids()

    def test_expired_session_answers_403_and_signs_in_again(self):
        self.w.seerr.add(1)
        self.s.pending_ids()
        self.w.seerr.session = False
        self.assertEqual(self.s.pending_ids(), {"1"})
        self.assertEqual(self.w.seerr_http.opener.count("POST", "/api/v1/auth/local"), 2)

    def test_missing_permission_does_not_loop_sign_in(self):
        self.w.seerr.permitted = False
        for _ in range(5):
            with self.assertRaises(RemoteError):
                self.s.pending_ids()
        self.assertLessEqual(self.w.seerr_http.opener.count("POST", "/api/v1/auth/local"), 2)

    def test_unusable_title_never_hides_a_request(self):
        self.w.seerr.add(1)
        self.w.seerr.add(2)
        self.w.seerr.add(3, media={})
        self.w.seerr.add(4, type="music")
        del self.w.seerr.details["/api/v1/movie/501"]  # Seerr answers 500 for an unknown title.
        titles = [p.title.split("\n")[0] for p in self.s.pending()]
        self.assertEqual(titles, ["Movie (TMDB 501)", "Film 2", "Request #3", "Request #4"])

    def test_known_requests_are_not_looked_up_again(self):
        self.w.seerr.add(1)
        self.w.bot.poll()
        self.w.bot.poll()
        self.assertEqual(self.w.seerr_http.opener.count("GET", "/api/v1/movie/501"), 1)

    def test_rich_details(self):
        self.w.seerr.add(1, type="tv", is4k=True, seasons=[{"seasonNumber": 2}, {"seasonNumber": 0}, {"bad": 1}])
        self.w.seerr.details["/api/v1/tv/501"] = {
            "name": "Example Show", "firstAirDate": "2020-05-01", "genres": [{"name": "Drama"}],
            "voteAverage": 7.84, "overview": "A synopsis.", "posterPath": "/poster.jpg"}
        item, = self.s.pending()
        self.assertEqual(item.title, "Example Show (2020)\nTV series · 4K · Drama · Rated 7.8/10\n"
                                     "Seasons: Specials, 2\nRequested by: Reader One\n\nA synopsis.")
        self.assertEqual(item.artwork, "https://image.tmdb.org/t/p/w500/poster.jpg")

    def test_issue_shapes(self):
        media = {"mediaType": "tv", "tmdbId": 77}
        self.w.seerr.details["/api/v1/tv/77"] = {"name": "Example Show"}
        self.w.seerr.issues = [
            {"id": 1, "issueType": 3, "media": media, "problemSeason": 1, "problemEpisode": 4,
             "comments": [{"message": "Out of sync"}, {"message": "later"}]},
            {"id": 2, "issueType": 9, "media": None, "comments": []},
            {"id": 3}]
        self.assertEqual([p.title for p in self.s.issues()], [
            "Example Show\nIssue ID: 1\nType: Subtitles · Season: 1 · Episode: 4\n\nDescription: Out of sync",
            "Issue #2\nIssue ID: 2\nType: Unknown\n\nDescription: No description available",
            "Issue #3\nIssue ID: 3\nType: Unknown\n\nDescription: No description available"])

    def test_invalid_responses_fail_closed(self):
        for reply in ([], {}, {"results": []}, {"results": [{}], "pageInfo": {"results": 1}},
                      {"results": [{"id": 1}], "pageInfo": {"results": 1}},
                      {"results": [], "pageInfo": {"results": 3}}, b"<html>"):
            with self.subTest(reply=reply):
                self.w.seerr_http.opener.handler = lambda *a, r=reply: r
                with self.assertRaises(ProtocolError):
                    self.s.pending_ids()


class SpokarrTests(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.s = self.w.services["spokarr"]

    def test_only_pending_with_rich_details(self):
        self.w.spokarr.add("a1", subtitle="A Tale", narrators=["Voice One"], minutes=125, release="2021-02-03",
                           series=[{"title": "Saga", "seq": "2"}], rating=4.5, summary="About a book.",
                           coverSmall="https://m.media-amazon.com/images/I/51aB+c._SL500_.jpg")
        self.w.spokarr.add("a2")
        self.w.spokarr.requests[1]["status"] = "available"
        item, = self.s.pending()
        self.assertEqual(item.title, "Book a1\nAudiobook · 2021 · 2 h 5 min · Rated 4.5/5\nSubtitle: A Tale\n"
                                     "Author: Author One\nNarrator: Voice One\nSeries: Saga, book 2\n"
                                     "Requested by: reader\n\nAbout a book.")
        self.assertTrue(item.artwork)

    def test_missing_details_use_fallbacks(self):
        self.w.spokarr.requests = [{"id": "a1", "status": "pending"}]
        self.assertEqual(self.s.pending()[0].title,
                         "Book request a1\nAudiobook\nAuthor: Unavailable\nRequested by: Unknown requester\n\n"
                         "Synopsis unavailable")

    def test_invalid_rows_fail_closed(self):
        for rows in ({}, [1], [{"id": "A/../x", "status": "pending"}], [{"id": "a"}],
                     [{"id": "a", "status": "pending"}] * 2):
            with self.subTest(rows=rows):
                self.w.spokarr.requests = rows
                with self.assertRaises(ProtocolError):
                    self.s.pending()

    def test_wrong_password_backs_off_below_lockout(self):
        self.w.spokarr.password_ok = False
        for _ in range(60):  # 15 minutes of polling
            with self.assertRaises(RemoteError):
                self.s.pending()
            self.w.clock.now += 15
        self.assertLess(self.w.spokarr_http.opener.count("POST", "/api/auth/login"), 8)

    def test_approval_notes(self):
        for status, note in (("downloading", "download started"), ("not_found", "no release available yet"),
                             ("failed", "download failed; check Spokarr"), ("processing", "")):
            self.w.spokarr.requests = []
            self.w.spokarr.add("a1")
            self.w.spokarr.approved_status = status
            self.s.pending_ids()
            self.assertEqual(self.s.decide("a1", "approve"), note)
        self.assertEqual(self.w.spokarr_http.opener.timeouts[-1], DECISION_TIMEOUT)


class Artwork(unittest.TestCase):
    def test_only_known_public_hosts(self):
        for url in ("http://image.tmdb.org/t/p/w500/a.jpg", "https://image.tmdb.org.evil.invalid/t/p/w500/a.jpg",
                    "https://image.tmdb.org/t/p/w500/../a.jpg", "https://image.tmdb.org/t/p/w500/a.jpg?x=1",
                    "https://m.media-amazon.com/images/I/../../a.jpg", "https://user@m.media-amazon.com/images/I/a.jpg",
                    "http://192.168.0.2/a.jpg", "file:///a.jpg", "https://m.media-amazon.com/images/I/a.jpg\n", None, 5):
            with self.subTest(url=url):
                self.assertIsNone(safe_artwork(url))
