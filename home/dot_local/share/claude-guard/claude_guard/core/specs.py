"""The options of each program a rule reads, one table per program or subcommand.

An option belongs here when it takes a value that would otherwise read as an operand, or when a
rule asks whether it was given. A program with no table still has its words read, but any
option leaves its reading incomplete, so a rule with an exception stays silent on it.
"""

from collections.abc import Mapping

from claude_guard.core.options import Table, table

LENIENT = table()

_GIT_LOG = """--stat,name-only,name-status,numstat,shortstat,no-patch,textconv,no-textconv,cached,
staged,color,no-color,oneline,graph,all,check,raw,patch,exit-code,no-ext-diff,no-index,merge-base,
first-parent,no-merges,merges,follow,reverse,minimal,patience,histogram,ignore-all-space,summary,
ignore-space-change,ignore-blank-lines,no-renames,no-prefix,decorate,no-decorate,abbrev-commit"""
_GIT_LOG_VALUES = """--format,pretty,since,until,after,before,author,grep,date,diff-filter,
max-count,skip,output,unified,word-diff[=]"""

PROGRAMS: Mapping[str, Table] = {
    "git": table(
        "C=", "c config=", "p paginate", "P no-pager",
        "--git-dir,work-tree,namespace,super-prefix,config-env=", "--exec-path[=]",
        "--bare,no-replace-objects,literal-pathspecs,no-optional-locks,no-advice",
    ),
    "git diff": table("s no-patch", "q quiet", "-pwbRz", "U unified[=]", "-GSOMCDB[=]",
                      _GIT_LOG, _GIT_LOG_VALUES, abbreviates=True),
    "git show": table("s no-patch", "q quiet", "-pwbRz", "U unified[=]", "-GSOMCDB[=]",
                      _GIT_LOG, _GIT_LOG_VALUES, abbreviates=True),
    "git log": table("s no-patch", "q quiet", "p patch", "u patch", "-wbRzcm", "U unified[=]",
                     "n max-count=", "-0123456789", "-GSOMCDBL[=]", _GIT_LOG, _GIT_LOG_VALUES,
                     abbreviates=True),
    "gh": table("R repo=", "--hostname,json,jq,template=", "q jq="),
    "gh auth status": table("t show-token", "h hostname=", "a active", "--json,jq,template="),
    "gcloud": table("--project,account,configuration,format,region,zone,verbosity=", "q quiet"),
    "aws": table("--region,profile,output,query,endpoint-url=", "--no-cli-pager,debug",
                 "--with-decryption"),
    "az": table("s subscription=", "o output=", "--query,name,vault-name,resource=", "n name="),
    "kubectl": table(
        "n namespace=", "o output=", "l selector=", "f filename=", "c container=",
        "--context,cluster,kubeconfig,user,server,token,as,field-selector,request-timeout=",
        "A all-namespaces", "w watch", "--watch-only,raw,flatten,minify,no-headers,show-labels",
    ),
    "npm": table("g global", "w workspace=", "--prefix,registry="),
    "sops": table(
        "d decrypt", "e encrypt", "i in-place", "r rotate", "--config,input-type,output-type=",
        "--extract,output,set,age=",
    ),
    "systemctl": table(
        "p property=", "P value-of=", "t type=", "H host=", "M machine=", "n lines=", "o output=",
        "-alqr", "--state,root,job-mode=", "--user,system,value,no-pager,all,full,quiet,now",
        "--no-legend,plain,failed,wait",
    ),
    "docker": table("H host=", "c context=", "l log-level=", "D debug", "--config="),
    "docker inspect": table("f format=", "s size", "--type="),
    "docker container inspect": table("f format=", "s size"),
    "env": table("i ignore-environment", "0 null", "v debug", "u unset=", "C chdir=",
                 "S split-string=", permutes=False),
    "printenv": table("0 null"),
    "export": table("-pfn"),
    "declare": table("-pxaAfFgilnrtu"),
    "set": table(permutes=False),
    "op": table("--reveal", "--account,vault,format,fields="),
    "security": table("-gw", "-alsDcCjGr="),
    "grep": table("c count", "q quiet", "-EFGPivwxhHnosaILrRzZlTUub", "-efmABCdD=",
                  "--include,exclude,exclude-dir,color,max-count,regexp,file="),
    "cut": table("d delimiter=", "f fields=", "c characters=", "b bytes=", "s only-delimited",
                 "--complement,output-delimiter="),
}  # fmt: skip

# Every program and subcommand above, and each shorter command on the way to one.
PREFIXES = frozenset(" ".join(name.split()[:length]) for name in PROGRAMS for length in range(1, 4))
