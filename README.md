# admingui Python task template

This repository is a [Copier](https://copier.readthedocs.io/) template for creating
Python-based [admingui](https://github.com/jvzantvoort/admingui) tasks.

## Create a task

From an admingui project directory:

```sh
copier copy gh:jvzantvoort/admingui-task-python .
```

Copier asks for the task directory, display name, description, and default command. The
generated task uses only Python's standard library.

Run it with:

```sh
admingui run <project> <task> --wait
```

## Generated files

| File | Purpose |
| --- | --- |
| `task.yaml` | admingui task definition, parameters, timeout, and stages |
| `run.py` | command runner and task workflow |
| `admingui_logging.py` | standard-library logging, stages, status, and subprocess helper |

`COMMAND` is split with `shlex`, not executed through a shell. Use a command such as
`sh -c 'command | another-command'` when shell features are required. The `VERBOSE`
parameter enables debug records.

## Updating a generated task

Run `copier update` from the generated project. Keep local changes in the generated task
where possible; Copier will show conflicts when a template update overlaps them.
