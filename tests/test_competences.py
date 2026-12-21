"""Skills over MCP (#68) : instructions reduites, skills completes, repli intact."""

import asyncio
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mcp import ClientSession, StdioServerParameters, stdio_client
from romeo_mcp import competences, noyau

SKILLS_ID = "io.modelcontextprotocol/skills"


def skills_disponibles() -> bool:
    try:
        from mcp.extensions.skills.server import Skills  # noqa: F401
        import yaml  # noqa: F401
    except ImportError:
        return False
    return True


class DecoupageTests(unittest.TestCase):
    def setUp(self):
        self.reduites, self.skills = competences.decouper(noyau.INSTRUCTIONS)

    def test_chaque_consigne_est_dans_le_noyau_ou_une_seule_skill(self):
        _, liste = competences.puces(noyau.INSTRUCTIONS)
        for puce in liste:
            places = [self.reduites.count(puce)] + [texte.count(puce) for _, texte in self.skills.values()]
            self.assertEqual(sum(places), 1, puce.splitlines()[0])

    def test_instructions_reduites_tiennent_dans_ce_que_les_clients_gardent(self):
        # Certains clients ne conservent que les 4096 premiers caracteres.
        self.assertLess(len(self.reduites), 4096)
        self.assertLess(len(self.reduites), len(noyau.INSTRUCTIONS) * 0.6)
        self.assertLess(self.reduites.index("- Espaces projet"), 200)
        for regle in ("mv -n", "mode 700", "python -m romeo_mcp update", "mcp_issue_report",
                      "job_submit(plan_id=..., confirm=true)", "Aucun calcul sur le noeud de login"):
            self.assertIn(regle, self.reduites)

    def test_le_renvoi_nomme_chaque_skill(self):
        for nom, (description, texte) in self.skills.items():
            self.assertIn(nom, self.reduites)
            self.assertTrue(description)
            self.assertLess(len(description), 1024)
            self.assertNotIn(texte.splitlines()[2], self.reduites)

    def test_une_puce_sans_place_est_refusee(self):
        with self.assertRaises(ValueError):
            competences.decouper(noyau.INSTRUCTIONS + "- Nouvelle consigne oubliee.\n")
        with self.assertRaises(ValueError):
            competences.decouper(noyau.INSTRUCTIONS.replace("- RomeoLLMTool", "- Romeo LLM"))

    def test_coupure_explicite_rend_les_instructions_completes(self):
        with patch.dict(os.environ, ROMEO_MCP_SKILLS="0"):
            self.assertEqual(competences.options_serveur(noyau.INSTRUCTIONS),
                             {"instructions": noyau.INSTRUCTIONS})

    def test_sans_extension_les_instructions_restent_completes(self):
        with patch.object(competences, "extension_skills", return_value=None):
            self.assertEqual(competences.options_serveur(noyau.INSTRUCTIONS),
                             {"instructions": noyau.INSTRUCTIONS})


class ProtocoleTests(unittest.TestCase):
    def initialiser(self, **extra):
        async def exercise():
            env = {**os.environ, "ROMEO_TOOL_PROFILE": "full", "ROMEO_ACCOUNT": "test-project",
                   "ROMEO_HOST": "invalid-offline-host", "PYTHONIOENCODING": "utf-8",
                   "PYTHONPATH": str(ROOT), **extra}
            params = StdioServerParameters(command=sys.executable, args=["-m", "romeo_mcp", "serve"], env=env)
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as client:
                    init = await client.initialize()
                    resources = [str(r.uri) for r in (await client.list_resources()).resources]
                    skill = None
                    if "skill://romeollm/SKILL.md" in resources:
                        skill = (await client.read_resource("skill://romeollm/SKILL.md")).contents[0].text
                    return init, resources, skill
        return asyncio.run(exercise())

    def test_stdio_publie_les_skills_et_reduit_les_instructions(self):
        if not skills_disponibles():
            self.skipTest("mcp >= 2.4 avec PyYAML (extra skills) absent")
        init, resources, skill = self.initialiser()
        reduites, skills = competences.decouper(noyau.INSTRUCTIONS)
        self.assertEqual(init.instructions, reduites)
        self.assertIn(SKILLS_ID, init.capabilities.extensions or {})
        for nom in skills:
            self.assertIn("skill://{}/SKILL.md".format(nom), resources)
        self.assertIn("romeo://cheatsheet", resources)
        self.assertIn("name: romeollm", skill)
        self.assertIn("romeollm_launch(confirm=true)", skill)

    def test_stdio_sans_skills_garde_les_instructions_completes(self):
        init, resources, _ = self.initialiser(ROMEO_MCP_SKILLS="0")
        self.assertEqual(init.instructions, noyau.INSTRUCTIONS)
        self.assertFalse(any(uri.startswith("skill://") for uri in resources))
        self.assertNotIn(SKILLS_ID, getattr(init.capabilities, "extensions", None) or {})


if __name__ == "__main__":
    unittest.main()
