'''
Author:     Sai Vignesh Golla
LinkedIn:   https://www.linkedin.com/in/saivigneshgolla/

Copyright (c) 2024-2026 Sai Vignesh Golla

License:    MIT License
            https://opensource.org/license/mit

GitHub:     https://github.com/GodsScion/Auto_job_applier_linkedIn

Support me: https://github.com/sponsors/GodsScion

version:    26.01.20.5.08

Modified for job-autopilot (see NOTICE.md): the config is generated, so this only
type-checks it. Username/password validation is gone (there are none), the fixed option
lists for free-text profile values (gender, ethnicity, citizenship) are relaxed, and
the job-autopilot settings are checked.
'''

__validation_file_path = ""

def check_int(var: int, var_name: str, min_value: int=0) -> bool | TypeError | ValueError:
    if not isinstance(var, int) or isinstance(var, bool): raise TypeError(f'"{var_name}" in "{__validation_file_path}" must be an Integer, got {var!r}')
    if var < min_value: raise ValueError(f'"{var_name}" in "{__validation_file_path}" must be >= {min_value}, got {var}')
    return True

def check_boolean(var: bool, var_name: str) -> bool | ValueError:
    if var is True or var is False: return True
    raise ValueError(f'"{var_name}" in "{__validation_file_path}" must be True or False, got {var!r}')

def check_string(var: str, var_name: str, options: list=[], min_length: int=0) -> bool | TypeError | ValueError:
    if not isinstance(var, str): raise TypeError(f'Invalid input for {var_name}. Expecting a String!')
    if min_length > 0 and len(var) < min_length: raise ValueError(f'Invalid input for {var_name}. Expecting a String of length at least {min_length}!')
    if len(options) > 0 and var not in options: raise ValueError(f'Invalid input for {var_name}. Expecting a value from {options}, not {var}!')
    return True

def check_list(var: list, var_name: str, options: list=[], min_length: int=0) -> bool | TypeError | ValueError:
    if not isinstance(var, list):
        raise TypeError(f'Invalid input for {var_name}. Expecting a List!')
    if len(var) < min_length: raise ValueError(f'Invalid input for {var_name}. Expecting a List of length at least {min_length}!')
    for element in var:
        if not isinstance(element, str): raise TypeError(f'Invalid input for {var_name}. All elements in the list must be strings!')
        if len(options) > 0 and element not in options: raise ValueError(f'Invalid input for {var_name}. Expecting all elements to be values from {options}. This "{element}" is NOT in options!')
    return True

def check_bounds(var: list, var_name: str) -> bool | TypeError | ValueError:
    if not isinstance(var, list) or len(var) != 2 or not all(isinstance(v, (int, float)) for v in var):
        raise TypeError(f'{var_name} must be [min_seconds, max_seconds]')
    if var[0] < 0 or var[1] < var[0]: raise ValueError(f'{var_name} must satisfy 0 <= min <= max')
    return True



from config.personals import *
def validate_personals() -> None | ValueError | TypeError:
    global __validation_file_path
    __validation_file_path = "config/personals.py"

    check_string(first_name, "first_name", min_length=1)
    check_string(middle_name, "middle_name")
    check_string(last_name, "last_name", min_length=1)
    check_string(phone_number, "phone_number")
    check_string(current_city, "current_city")
    check_string(street, "street")
    check_string(state, "state")
    check_string(zipcode, "zipcode")
    check_string(country, "country")
    check_string(ethnicity, "ethnicity")
    check_string(gender, "gender")
    check_string(disability_status, "disability_status")
    check_string(veteran_status, "veteran_status")



from config.questions import *
def validate_questions() -> None | ValueError | TypeError:
    global __validation_file_path
    __validation_file_path = "config/questions.py"

    check_string(default_resume_path, "default_resume_path", min_length=1)
    check_string(years_of_experience, "years_of_experience")
    check_string(require_visa, "require_visa", ["Yes", "No"])
    check_string(website, "website")
    check_string(linkedIn, "linkedIn")
    check_string(legally_authorized, "legally_authorized", ["Yes", "No"])
    check_string(us_citizenship, "us_citizenship")
    check_string(desired_salary, "desired_salary")
    check_int(notice_period, "notice_period", -1)
    check_string(linkedin_headline, "linkedin_headline")
    check_string(linkedin_summary, "linkedin_summary")
    check_string(cover_letter, "cover_letter")
    check_string(recent_employer, "recent_employer")
    check_string(confidence_level, "confidence_level")

    check_boolean(pause_before_submit, "pause_before_submit")
    check_boolean(pause_at_failed_question, "pause_at_failed_question")
    check_boolean(overwrite_previous_answers, "overwrite_previous_answers")
    if pause_before_submit or pause_at_failed_question:
        raise ValueError("Unattended runs cannot pause: pause_before_submit and pause_at_failed_question must be False")


from config.search import *
def validate_search() -> None | ValueError | TypeError:
    global __validation_file_path
    __validation_file_path = "config/search.py"

    check_list(search_terms, "search_terms", min_length=1)
    check_string(search_location, "search_location")
    check_int(switch_number, "switch_number", 1)
    check_boolean(randomize_search_order, "randomize_search_order")
    check_boolean(url_filters, "url_filters")
    check_int(time_posted_seconds, "time_posted_seconds", 0)

    check_string(sort_by, "sort_by", ["", "Most recent", "Most relevant"])
    check_string(date_posted, "date_posted", ["", "Any time", "Past month", "Past week", "Past 24 hours"])
    check_string(salary, "salary")

    check_boolean(easy_apply_only, "easy_apply_only")
    if not easy_apply_only:
        raise ValueError("job-autopilot only runs LinkedIn Easy Apply: easy_apply_only must be True")

    check_list(experience_level, "experience_level", ["Internship", "Entry level", "Associate", "Mid-Senior level", "Director", "Executive"])
    check_list(job_type, "job_type", ["Full-time", "Part-time", "Contract", "Temporary", "Volunteer", "Internship", "Other"])
    check_list(on_site, "on_site", ["On-site", "Remote", "Hybrid"])

    check_list(companies, "companies")
    check_list(location, "location")
    check_list(industry, "industry")
    check_list(job_function, "job_function")
    check_list(job_titles, "job_titles")
    check_list(benefits, "benefits")
    check_list(commitments, "commitments")

    check_boolean(under_10_applicants, "under_10_applicants")
    check_boolean(in_your_network, "in_your_network")
    check_boolean(fair_chance_employer, "fair_chance_employer")

    check_boolean(pause_after_filters, "pause_after_filters")

    check_list(about_company_bad_words, "about_company_bad_words")
    check_list(about_company_good_words, "about_company_good_words")
    check_list(bad_words, "bad_words")
    check_list(title_include, "title_include")
    check_list(title_exclude, "title_exclude")
    check_boolean(security_clearance, "security_clearance")
    check_boolean(did_masters, "did_masters")
    check_int(current_experience, "current_experience", -1)



from config.secrets import use_AI, ai_provider, llm_model
def validate_secrets() -> None | ValueError | TypeError:
    global __validation_file_path
    __validation_file_path = "config/secrets.py"

    check_boolean(use_AI, "use_AI")
    check_string(ai_provider, "ai_provider", ["claude-code"])
    check_string(llm_model, "llm_model", min_length=1)


from config.settings import *
def validate_settings() -> None | ValueError | TypeError:
    global __validation_file_path
    __validation_file_path = "config/settings.py"

    check_boolean(close_tabs, "close_tabs")
    check_boolean(follow_companies, "follow_companies")
    check_boolean(run_non_stop, "run_non_stop")
    check_boolean(alternate_sortby, "alternate_sortby")
    check_boolean(cycle_date_posted, "cycle_date_posted")
    check_boolean(stop_date_cycle_at_24hr, "stop_date_cycle_at_24hr")

    check_string(file_name, "file_name", min_length=1)
    check_string(failed_file_name, "failed_file_name", min_length=1)
    check_string(logs_folder_path, "logs_folder_path", min_length=1)

    check_int(click_gap, "click_gap", 0)

    check_boolean(run_in_background, "run_in_background")
    check_boolean(disable_extensions, "disable_extensions")
    check_boolean(stop_before_submit, "stop_before_submit")
    check_boolean(smooth_scroll, "smooth_scroll")
    check_boolean(auto_manage_driver, "auto_manage_driver")

    check_string(chrome_user_data_dir, "chrome_user_data_dir", min_length=1)
    check_string(results_file, "results_file", min_length=1)
    check_string(db_path, "db_path", min_length=1)
    check_int(max_attempts, "max_attempts", 0)
    check_int(max_submissions, "max_submissions", 0)
    check_int(per_company_cap, "per_company_cap", 0)
    check_bounds(job_gap_seconds, "job_gap_seconds")
    check_bounds(search_gap_seconds, "search_gap_seconds")
    check_bounds(long_break_seconds, "long_break_seconds")
    check_int(long_break_every, "long_break_every", 0)
    check_int(max_result_pages, "max_result_pages", 1)
    check_boolean(extract_skills_with_ai, "extract_skills_with_ai")



def validate_config() -> bool | ValueError | TypeError:
    '''
    Runs all validation functions to validate all variables in the config files.
    '''
    validate_personals()
    validate_questions()
    validate_search()
    validate_secrets()
    validate_settings()
    return True
