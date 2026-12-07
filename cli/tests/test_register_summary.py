from robot_md.register import registered_summary, robot_page_url


def test_robot_page_is_the_human_page_on_the_same_registry():
    url = robot_page_url(
        "RRN-000000000016",
        "https://robotregistryfoundation.org/v2/robots/register",
    )
    assert url == "https://robotregistryfoundation.org/r/RRN-000000000016"
    assert robot_page_url("RRN-000000000016", "http://localhost:8811/v2/robots/register") == (
        "http://localhost:8811/r/RRN-000000000016"
    )


def test_summary_names_the_private_key_to_back_up():
    out = registered_summary(
        "RRN-000000000016", "https://robotregistryfoundation.org/v2/robots/register"
    )
    assert "RRN-000000000016.signing.json" in out
    assert "Back it up" in out
    assert "/r/RRN-000000000016" in out
