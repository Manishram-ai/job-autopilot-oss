from autopilot.discovery.prefilter import company_reason


def row(company, url="https://example.com/job/1", apply_url=None):
    return {"company": company, "url": url, "apply_url": apply_url}


def test_company_whole_word_any_case():
    s = {"company_exclude": ["Amazon"]}
    assert company_reason(row("Amazon.com"), s) == "company_excluded"
    assert company_reason(row("Amazon Web Services (AWS)"), s) == "company_excluded"
    assert company_reason(row("amazon"), s) == "company_excluded"
    assert company_reason(row("Amazonia Labs"), s) is None
    assert company_reason(row("Acme"), s) is None


def test_apply_host():
    s = {"apply_host_exclude": ["amazon.jobs"]}
    assert company_reason(row("Audible", apply_url="https://www.amazon.jobs/en/jobs/123"), s) == "company_excluded"
    assert company_reason(row("Audible", url="https://jobs.lever.co/audible/x"), s) is None


def test_empty_config():
    assert company_reason(row("Amazon"), {}) is None
