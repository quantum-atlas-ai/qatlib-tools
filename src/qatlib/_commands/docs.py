"""Read the handbook and locate installed Skills."""
import sys

from qatlib import distribution_version
from qatlib._commands.result import UsageError
from qatlib._commands.skills import path_result
from qatlib._manual import manual, skills
from qatlib._skill_catalog import load_catalog


def run(args):
    data = {"lang": args.lang, "package_version": distribution_version()}
    if args.skill_path is not None:
        if args.topic:
            raise UsageError("--skill-path does not take a topic")
        result, printer = path_result(load_catalog(), args.skill_path)
        return {**data, **result, "skill": args.skill_path}, printer

    readme, topics = manual(args.lang)
    if not readme.is_file():
        raise FileNotFoundError("the packaged handbook is unavailable")
    if args.list:
        if args.topic:
            raise UsageError("--list does not take a topic")
        return {**data, "topics": list(topics), "skills": list(skills())}, lambda: print("\n".join(topics))
    if args.topic and args.topic not in topics:
        raise UsageError(f"unknown topic: {args.topic}")
    path = topics[args.topic] if args.topic else readme
    data.update(topic=args.topic, path=str(path))
    if args.path:
        return data, lambda: print(path)

    content = path.read_bytes()
    if args.json:
        data["content"] = content.decode("utf-8")

    def print_content():
        if hasattr(sys.stdout, "buffer"):
            sys.stdout.buffer.write(content)
        else:
            print(content.decode("utf-8"), end="")

    return data, print_content
