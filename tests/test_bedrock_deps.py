"""
The bedrock embedding path must be importable wherever engram is installed.

0.6.0 was proven inside Hermes on a test box with ENGRAM_EMBED_PROVIDER=bedrock
and the published-style image crashed: "No module named boto3". Our own AMI
image had boto3 added by hand, which hid it. boto3 is now the `bedrock` extra
(requirements-bedrock.txt, pyproject [bedrock]) and the Dockerfile installs it.
"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(name):
    with open(os.path.join(ROOT, name)) as fh:
        return fh.read()


class TestBedrockDependency(unittest.TestCase):
    def test_boto3_is_pinned_in_the_bedrock_extra(self):
        reqs = [l.strip() for l in _read("requirements-bedrock.txt").splitlines()
                if l.strip() and not l.startswith("#")]
        boto = [l for l in reqs if l.startswith("boto3")]
        self.assertEqual(len(boto), 1)
        self.assertRegex(boto[0], r"<\s*2", "capped by major like every runtime dependency")
        self.assertIn('bedrock = ["' + boto[0] + '"]', _read("pyproject.toml"),
                      "pyproject [bedrock] extra and requirements-bedrock.txt agree")

    def test_dockerfile_installs_the_bedrock_extra(self):
        docker = _read("Dockerfile")
        self.assertRegex(docker, r"COPY[^\n]*requirements-bedrock\.txt")
        self.assertRegex(docker, r"pip install[^\n]*(\\\n[^\n]*)*-r requirements-bedrock\.txt")

    def test_bedrock_path_imports_and_builds_a_client(self):
        # No network and no credentials needed: building a boto3 client only
        # needs the region. This is the line that crashed in the image.
        from path_memory import embed
        import boto3  # noqa: F401  (the import that failed)
        embed._bedrock_client.cache_clear()
        client = embed._bedrock_client()
        self.assertEqual(client.meta.service_model.service_name, "bedrock-runtime")
        self.assertTrue(hasattr(client, "invoke_model"))


if __name__ == "__main__":
    unittest.main()
