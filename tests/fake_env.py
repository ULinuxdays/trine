import os

FAKE_ENV = ("FAKE_FIXTURE", "FAKE_REPLIES", "FAKE_DELAY", "FAKE_EXIT",
            "FAKE_STDERR", "FAKE_MCP_LIST", "FAKE_GRANDCHILD", "FAKE_STUBBORN_CHILD",
            "FAKE_CLEAN_ENV", "FAKE_LINGER", "FAKE_DENY")


def isolate_fake_env(test):
    """Clear the FAKE_* knobs for one test and put the caller's back afterwards."""
    saved = {k: os.environ.pop(k, None) for k in FAKE_ENV}

    def restore():
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    test.addCleanup(restore)
