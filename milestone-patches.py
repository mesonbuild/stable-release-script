#!/usr/bin/env python3
#
# Author: Nirbheek Chauhan <nirbheek.chauhan@gmail.com>
# License: Apache-2.0
#
# A tool to fetch all the patches in the PRs for a milestone. Used for making
# stable releases for Meson with `git am <patch>`.
#
# TODO: We currently fetch patches from the PR instead of the patches that went
# into the master branch of the repository. This means that f.ex., squashed PRs
# are not handled correctly. Maybe we should fetch SHAs from the repository
# instead and use `git cherry-pick` instead. It's easier to resolve conflicts
# this way.
from __future__ import annotations

import os
import sys
import argparse
import requests
import typing as T
import subprocess
from pathlib import Path
from configparser import ConfigParser

from github import Github

class CommaSeparatedList(argparse.Action):
    def __call__(self, parser, namespace, value, option_string=None):
        current = getattr(namespace, self.dest) or []
        # Convert comma-separated string to list
        additional = [int(v) for v in value.split(',')]
        setattr(namespace, self.dest, current + additional)

# Parse arguments
parser = argparse.ArgumentParser(prog="milestone-patches")
parser.add_argument('milestone', type=int,
                    help='Github milestone number')
parser.add_argument('--no-verify', '-n', default=False, action='store_true',
                    help='Don\'t verify that all issues have their fixes milestoned')
parser.add_argument('--allow-closed-prs', default=False, action='store_true',
                    help='Proceed even with closed pull requests')
parser.add_argument('--ignore-issues', action=CommaSeparatedList, default=[],
                    help='Don\'t verify this comma-separated list of issues')
parser.add_argument('--debug', '-d', default=False, action='store_true',
                    help='Print verbose debug output')
options = parser.parse_args()

if not os.path.isfile('config.cfg'):
    print('Copy config-example.cfg to config.cfg and set the values in it')
    sys.exit(1)

parser = ConfigParser()
parser.read('config.cfg')
config = parser['default']

def print_debug(*args, **kwargs):
    if options.debug:
        print(*args, **kwargs)

def print_step(*args, **kwargs):
    if options.debug:
        print(*args, **kwargs)
    else:
        print(*args, **kwargs, end='', flush=True)

def print_progress(*args, **kwargs):
    if options.debug:
        print(*args, **kwargs)
    else:
        print('.', end='', flush=True)

def issue_get_closing_sha(issue):
    '''
    Github's API does not give us a way to find the PR or commit that closed an
    issue. So we have to parse the event list and hope to find a 'reference'
    event that contains a commit_id and a commit_url that caused that event.
    Then, if it's the one made immediately after the issue was closed and also
    points to our repository, it's probably the right one.
    '''
    q = '''
    query($issue: Int!)
    {
      repository(owner: "mesonbuild", name: "meson") {
        issue(number: $issue) {
          closedByPullRequestsReferences(includeClosedPrs:true, first:10) {
            nodes {
              permalink
              mergeCommit { oid }
            }
          }
        }
      }
    }'''
    resp = issue.requester.graphql_query(q, {'issue': issue.number})
    for i in resp[1]['data']['repository']['issue']['closedByPullRequestsReferences']['nodes']:
        if not i['permalink'].startswith('https://github.com/mesonbuild/meson/pull/'):
            raise AssertionError('Closing PR for issue {} has a url to a different repo: {!r}'.format(issue.number, i['permalink']))
        if not i['mergeCommit']:
            continue
        return i['mergeCommit']['oid']

    if issue.state != 'closed':
        raise AssertionError('Issue {} is not closed, double-check'.format(issue.number))

    print('Issue {} was closed, but could not find associated PR'.format(issue.number))
    return None

def pr_get_merging_sha(issuepr):
    '''
    Find the merge commit SHA that went into the repository. If the PR was
    rebased, this will be the latest commit SHA in that series, and if it was
    squashed, this is that commit SHA.
    '''
    references = []
    for e in issuepr.get_events():
        # Find the event in which the PR was merged
        if e.event != 'merged' and e.event != 'closed' and e.event != 'referenced':
            continue
        print_debug(f'found event {e.event} for PR {issuepr.number}')
        if not e.commit_id or not e.commit_url:
            print('\nWARNING: PR {} was {} but no commit was associated!?'.format(issuepr.number, e.event))
            continue
        if not e.commit_url.startswith('https://api.github.com/repos/mesonbuild/meson/commits/'):
            print_debug('skipping {} event for PR {} with url to a different repo: {!r}'.format(e.event, issuepr.number, e.commit_url))
            continue
        if e.event == 'merged':
            return e.commit_id
        references.append(e.commit_id)
    references = list(dict.fromkeys(references))
    if not references:
        raise AssertionError('PR {} is not merged, double-check'.format(issuepr.number))
    if len(references) > 1:
        print(f'\nmore than one commit for PR {issuepr.number}, backport it by hand')
        exit(1)
    print(f'\nWARNING: falling back to references for PR {issuepr.number}')
    return references[0]

def pr_get_repo_shas(issuepr, repo):
    # Fetch and store the commits in the PR
    pr = issuepr.as_pull_request()
    pr_shas = {}
    for c in pr.get_commits():
        pr_shas[(c.commit.author.date, c.commit.message)] = c.sha
    # Find the top commit that has (N = pr.commits) parents from the pull request
    merge_sha = pr_get_merging_sha(issuepr)
    merge_commit = repo.get_commit(merge_sha)
    if len(merge_commit.parents) == 2:
        print_debug('{!r} was merged'.format(issuepr))
        # It's a merge commit, the second parent is the top commit
        top_sha = merge_commit.parents[1].sha
    else:
        # It's either a rebased commit, and hence exactly what we need, or
        # a squashed commit, which is a new commit and impossible to detect.
        top_sha = merge_sha
    # Compare commit message + date of commits in the PR with the commits in
    # the repo to find the list of actual commit SHAs that went into the
    # repository
    repo_shas = []
    if pr.merged:
        for c in repo.get_commits(top_sha)[:pr.commits]:
            key = (c.commit.author.date, c.commit.message)
            if key not in pr_shas:
                print('WARNING: Could not find commit {!r} from PR {!r} -- squashed?'.format(c.commit.message, issuepr))
            repo_shas.append(c.sha)
    if not repo_shas:
        if not pr.merged:
            print_debug('{!r} was merged manually'.format(issuepr))
        else:
            # None of the commits could be found, it's probably a squashed commit. Return it.
            print_debug('{!r} was squashed'.format(issuepr))
        return [top_sha]
    if top_sha == merge_sha:
        print_debug('{!r} was rebased + merged'.format(issuepr))
    return repo_shas

def verify_issue_fixes_are_milestoned(repo, issues, pulls):
    print_step("Fetching issues on the milestone ...")
    shas = {}
    for issuepr in pulls:
        print_progress(f'found PR {issuepr.number}')
        for sha in pr_get_repo_shas(issuepr, repo):
            if sha in shas:
                raise AssertionError('Tried to add commit {} from PR {!r}, but already have the same commit from PR {!r}'.format(sha, issuepr, shas[sha]))
            shas[sha] = issuepr
    if not options.debug:
        print(" done.", flush=True)

    print_step("Verifying that all issues have an associated pull request ...")
    for issue in issues:
        print_progress(f'checking PR for issue {issue.number}')
        sha = None
        try:
            sha = issue_get_closing_sha(issue)
        except:
            print(f'WARNING: Could not fetch closing sha for issue {issue}')
            pass
        if not sha:
            continue
        if sha not in shas:
            print('WARNING: Could not find a PR that closed issue {!r} ({}'.format(issue, sha))
    if not options.debug:
        print(" done.", flush=True)

    for sha, issuepr in shas.items():
        print_debug(sha, issuepr)

# Instance!
g = Github(config['api-token'])
# Repository!
repo = g.get_repo(config['repo'])

# Milestone number for stable release
m = repo.get_milestone(options.milestone)

print_step("Fetching issue list for milestone {} ...".format(m.title))

issues = {}
pulls = {}
all_merged = True
for issue in repo.get_issues(milestone=m, state="closed"):
    if issue.pull_request:
        print_progress(f'found PR {issue.number}')
        as_pr = issue.as_pull_request()
        if not as_pr.merged:
            print('\nPull request {} was closed, not merged.'.format(as_pr.html_url))
            all_merged = False
        pulls[issue.closed_at] = issue
    else:
        print_progress(f'found issue {issue.number}')
        issues[issue.closed_at] = issue
if not all_merged and not options.allow_closed_prs:
    print('Remove them from milestone or pass --allow-closed-prs')
    exit(1)

print("found {} closed issues and {} merged pull-requests".format(len(issues), len(pulls)))
os.makedirs('patches', exist_ok=True)

if issues and not options.no_verify:
    check_issues = filter(lambda x: x.number not in options.ignore_issues, issues.values())
    verify_issue_fixes_are_milestoned(repo, check_issues, pulls.values())

def pr_to_patch(shas: T.List[str]) -> T.Optional[str]:
    resp = []
    for sha in reversed(shas):
        url = repo.get_commit(sha).html_url + '.patch'
        r = requests.get(url)
        if r.status_code != 200:
            # Print url for manual checking
            print(" failed: {} ({})".format(r.status_code, url))
            return
        cherrypick = f'--trailer=(cherry picked from commit {sha})=deleteme'
        gitfilter = subprocess.Popen(['git', 'interpret-trailers', cherrypick], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        patch = gitfilter.communicate(r.text)[0]
        patch = patch.replace('=deleteme:', '')
        resp.append(patch)
        resp.append('')

    print(' ok')
    return '\n'.join(resp) + '\n'



# Fetch and write patches from all PRs
for d, issuepr in pulls.items():
    # Name the patch
    url = issuepr.pull_request.patch_url
    fname = Path('{}--PR{}'.format(d.strftime('%Y-%m-%dT%H%M%S'), os.path.basename(url)))
    fdir = Path('patches')
    foname = fdir / fname
    if foname.exists() or (fdir / 'done' / fname).exists():
        print("{} already exists, skipping".format(fname))
        continue
    # Fetch the patch if required
    print_step("Fetching patch for PR #{} ...".format(issuepr.number))
    shas = pr_get_repo_shas(issuepr, repo)
    patch = pr_to_patch(shas)
    if not patch:
        continue
    print("Writing to {}".format(foname))
    with open(foname, 'w') as f:
        f.write(patch)
