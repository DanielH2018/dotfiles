"""The options of each program a rule reads, one table per program or subcommand.

An option belongs here when it takes a value that would otherwise read as an operand, or when a
rule asks whether it was given. A program with no table still has its words read, but any
option leaves its reading incomplete, so a rule with an exception stays silent on it.
"""

from collections.abc import Mapping

from claude_guard.core.options import Table, table
from claude_guard.core.wrappers import SHELL, SHELLS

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
    **dict.fromkeys(("git diff", "git show"), table(
        "s no-patch", "q quiet", "-pwbRz", "U unified[=]", "-GSOMCDB[=]", _GIT_LOG,
        _GIT_LOG_VALUES, abbreviates=True)),
    "git log": table("s no-patch", "q quiet", "p patch", "u patch", "-wbRzcm", "U unified[=]",
                     "n max-count=", "-0123456789", "-GSOMCDBL[=]", _GIT_LOG, _GIT_LOG_VALUES,
                     abbreviates=True),
    "git push": table(
        "f force", "n dry-run", "q quiet", "v verbose", "u set-upstream", "d delete", "4 ipv4",
        "6 ipv6", "o push-option=", "--no-force,force-if-includes,porcelain,tags,follow-tags",
        "--all,branches,mirror,prune,atomic,no-atomic,no-verify,verify,thin,no-thin,progress",
        "--no-progress,no-force-with-lease,no-signed", "--receive-pack,exec,repo=",
        "--recurse-submodules=", "--force-with-lease,signed[=]", abbreviates=True,
    ),
    "git commit": table(
        "n no-verify", "a all", "v verbose", "q quiet", "s signoff", "p patch", "e edit",
        "i include", "o only", "z null", "m message=", "F file=", "C reuse-message=",
        "c reedit-message=", "t template=", "S gpg-sign[=]", "u untracked-files[=]",
        "--amend,allow-empty,allow-empty-message,no-edit,dry-run,verify,no-gpg-sign,no-signoff",
        "--reset-author,short,branch,porcelain,long,no-status,status,no-post-rewrite",
        "--author,date,trailer,cleanup,fixup,squash,pathspec-from-file=", abbreviates=True,
    ),
    "git config": table(
        "f file=", "--global,system,local,worktree,get,get-all,get-regexp,unset,unset-all,add",
        "--replace-all,list,show-origin,show-scope,name-only,bool,int,path,includes", "l list",
        "e edit", "z null", "--blob,type,default=", "--remove-section,rename-section",
    ),
    "gh": table("R repo=", "--hostname,json,jq,template=", "q jq="),
    "gh auth status": table("t show-token", "h hostname=", "a active", "--json,jq,template="),
    "gh api": table(
        "X method=", "f raw-field=", "F field=", "H header=", "q jq=", "t template=",
        "p preview=", "--input,cache,hostname=", "--paginate,slurp,silent,verbose", "i include",
    ),
    "gh pr create": table("t title=", "b body=", "F body-file=", "B base=", "H head=", "d draft",
                          "R repo=", "f fill", "w web"),
    "gh pr edit": table("t title=", "b body=", "F body-file=", "B base=", "R repo="),
    "gh variable set": table("b body=", "e env=", "f env-file=", "o org=", "r repos=", "R repo=",
                             "v visibility="),
    **dict.fromkeys(("gh variable delete", "gh variable remove"),
                    table("e env=", "o org=", "R repo=")),
    "gh issue create": table("t title=", "b body=", "F body-file=", "l label=", "R repo="),
    "gh pr checks": table("--watch,fail-fast,required", "R repo=", "i interval=", "--json=",
                          "q jq="),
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
    **dict.fromkeys(("fdisk", "sfdisk"), table("l list")),
    "parted": table("l list", "s script"),
    "env": table("i ignore-environment", "0 null", "v debug", "u unset=", "C chdir=",
                 "S split-string=", permutes=False),
    "printenv": table("0 null"),
    "export": table("-pfn"),
    "declare": table("-pxaAfFgilnrtu"),
    "set": table(permutes=False),
    "op": table("--reveal", "--account,vault,format,fields="),
    "security": table("-gw", "-alsDcCjGr="),
    **dict.fromkeys(("grep", "egrep", "fgrep"), table(
        "c count", "q quiet", "-EFGPivwxhHnosaILrRzZlTUub", "-efmABCdD=",
        "--include,exclude,exclude-dir,color,max-count,regexp,file=")),
    "rg": table("c count", "q quiet", "-FHILNPSUVabhilnopsuvwxz0", "-ABCEMTdefgjmrt=", """--hidden,
                no-ignore,files,ignore-case,smart-case,fixed-strings,line-number,no-line-number,
                files-with-matches,no-heading,word-regexp,only-matching,multiline,no-filename""",
                "--glob,type,type-not,max-count,context,after-context,before-context,regexp,sort="),
    **dict.fromkeys(SHELLS, SHELL),
    "rm": table("r recursive", "R recursive", "f force", "-idvI", "--one-file-system,verbose",
                "--preserve-root,no-preserve-root,dir", "--interactive[=]"),
    "cp": table("t target-directory=", "S suffix=", "-abdfHiLlnPpRrsTuvxZ"),
    "mv": table("t target-directory=", "S suffix=", "-bfinTuvZ"),
    "ln": table("t target-directory=", "S suffix=", "-bdFfiLnPrsTv"),
    "install": table("t target-directory=", "S suffix=", "-gmo=", "-bCcDdpsTv",
                     "--mode,owner,group="),
    "rsync": table("-avzrlptgoDnhPHAXSuxcqRW", "e rsh=", "--exclude,include,filter,bwlimit=",
                   "--delete,dry-run,progress,stats,checksum,partial,mkpath"),
    "scp": table("-346ABCpqrTv", "-cDFiJloPSX="),
    "tee": table("-aip"),
    "touch": table("-acfhm", "-drt="),
    "truncate": table("-co", "s size=", "r reference="),
    "chmod": table("-cfvRrwxXst", "--recursive,reference="),
    "chown": table("-cfhvRHLP", "--recursive", "--reference,from="),
    "sed": table("n quiet", "E regexp-extended", "r regexp-extended", "s separate", "u unbuffered",
                 "z null-data", "e expression=", "f file=", "l line-length=", "i in-place[=]",
                 "--follow-symlinks,posix,debug,sandbox"),
    "perl": table("-01234567aclnpsuwW", "i in-place[=]", "E e=", "-FImM="),
    "yq": table("i inplace in-place", "-rnejPCMNs0", "-oIpf="),
    "awk": table("F field-separator=", "v assign=", "f file="),
    "jq": table("-cnrRsSjaCMe", "f from-file=", "L=", "--tab,raw-output0,seq,stream,args,jsonargs",
                "--indent="),
    "sort": table("-bcCdfghiMmnRrsuVz", "k key=", "o output=", "-StT=", "--parallel="),
    "head": table("n lines=", "c bytes=", "-0123456789qvz"),
    "tail": table("n lines=", "c bytes=", "s sleep-interval=", "f follow", "F follow",
                  "-0123456789qvz", "--pid,retry=", "--follow[=]"),
    "cat": table("-AbeEnstTuv"),
    "base64": table("d decode", "i ignore-garbage", "w wrap="),
    "wc": table("-cmlLw"),
    "curl": table(
        "-sSfLkvIiNgG46O", "o output=", "-dHXuATFbceKmrwxyYzCDEPQt=", "--fail,silent,location",
        "--retry,max-time,connect-timeout,data,data-raw,data-binary,header,request,user,url=",
        "--write-out,form,cookie,cookie-jar,cacert,cert,key,resolve,interface,range,json=",
        "--output-dir=", "--compressed,insecure,show-error,remote-name,include,head,http1.1",
        "--fail-with-body,no-progress-meter,no-buffer,globoff,verbose",
    ),
    "wget": table("O output-document=", "-qncSN", "-PoUTte=", "--header,timeout,tries="),
    "sleep": table(),
    "cut": table("d delimiter=", "f fields=", "c characters=", "b bytes=", "s only-delimited",
                 "--complement,output-delimiter="),
}  # fmt: skip

# Every program and subcommand above, and each shorter command on the way to one.
PREFIXES = frozenset(" ".join(name.split()[:length]) for name in PROGRAMS for length in range(1, 4))
