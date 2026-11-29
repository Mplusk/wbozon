import pathlib
import unittest


class SchedulePackagingTests(unittest.TestCase):
    def test_docker_copies_schedule_modules(self):
        source = pathlib.Path(__file__).with_name('Dockerfile').read_text(encoding='utf-8')
        copied = set()
        for line in source.splitlines():
            if line.startswith('COPY ') and line.endswith(' ./'):
                copied.update(line.split()[1:-1])
        for name in ('content_factory_live_schedule.py', 'content_factory_schedule_ui.py',
                     'content_factory_schedule_cli.py', 'content_factory_schedule_pipe_cli.py'):
            self.assertIn(name, copied)
            self.assertTrue(pathlib.Path(__file__).with_name(name).is_file())



if __name__ == '__main__': unittest.main()
