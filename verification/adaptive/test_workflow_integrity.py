import unittest
import ast
import json
import os
import tempfile
from pathlib import Path
from runtime.quiet_telegram import configure
from runtime.workflow_integrity import apply, repository_owned_skill


class WorkflowIntegrity(unittest.TestCase):
    def test_production_profile_does_not_schedule_automatic_skill_rewrites(self):
        config={'skills':{'creation_nudge_interval':10,'other':'preserved'}}
        configure(config)
        self.assertEqual(0,config['skills']['creation_nudge_interval'])
        self.assertEqual('preserved',config['skills']['other'])
        self.assertIs(False,config['platforms']['telegram']['gateway_restart_notification'])

    def test_owned_name_cannot_be_hidden_in_a_category(self):
        for name,category in [('horror-studio',None),('group/horror-studio',None),('note','horror-studio')]:
            self.assertTrue(repository_owned_skill(name,category))
        self.assertFalse(repository_owned_skill('other-skill'))

    def test_raw_code_is_hidden_but_existing_browser_tools_remain(self):
        config={'mcp_servers':{'playwright':{'tools':{'exclude':['unrelated']}}}}
        configure(config)
        self.assertEqual(['browser_run_code','browser_run_code_unsafe','unrelated'],config['mcp_servers']['playwright']['tools']['exclude'])

    @unittest.skipUnless(os.environ.get('HERMES_MCP_SOURCE'),'Pinned runtime source path required')
    def test_pinned_skill_manager_refuses_rewrite_before_any_file_action(self):
        source=Path(os.environ['HERMES_MCP_SOURCE']).with_name('skill_manager_tool.py')
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'tools').mkdir();file=root/'tools/skill_manager_tool.py';file.write_bytes(source.read_bytes())
            apply(root);first=file.read_bytes();apply(root);self.assertEqual(first,file.read_bytes())
            tree=ast.parse(first);node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='skill_manage')
            scope={'tool_error':lambda text,**kwargs:json.dumps({'error':text,**kwargs})}
            exec(compile(ast.Module(body=[node],type_ignores=[]),'<skill-manager>','exec'),scope)
            for action in ['patch','edit','delete','write_file','remove_file','create']:
                result=json.loads(scope['skill_manage'](action=action,name='horror-studio',file_content='bad'))
                self.assertFalse(result['success']);self.assertIn('repository-managed',result['error'])
