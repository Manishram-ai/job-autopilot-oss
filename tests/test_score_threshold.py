import sqlite3

from autopilot.tailor.scoring import threshold

SC = {"min_score": 55, "min_score_new_grad": 35}


def _row(title):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    return c.execute("SELECT ? AS title", (title,)).fetchone()


def test_new_grad_titles_get_the_lower_bar_from_a_db_row():
    for t in ("Software Engineer, New Grad 2026", "Entry Level Software Developer", "Junior Backend Engineer",
              "Software Engineer I", "Associate Software Engineer", "Software Engineer 1 - Payments"):
        assert threshold(_row(t), SC) == 35, t


def test_other_titles_keep_the_main_bar():
    for t in ("Software Engineer", "Backend Engineer II", "Machine Learning Engineer", None):
        assert threshold(_row(t), SC) == 55, t


def test_plain_dict_and_no_new_grad_setting():
    assert threshold({"title": "New Grad SWE"}, SC) == 35
    assert threshold({"title": "New Grad SWE"}, {"min_score": 60}) == 60
