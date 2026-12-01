import os

# The scripts default their repository settings from GITHUB_REPOSITORY, and the tests describe loft-enterprise, the
# repository the autopilot was built on; the runner that hosts these tests is a different one.
os.environ["GITHUB_REPOSITORY"] = "loft-sh/loft-enterprise"
