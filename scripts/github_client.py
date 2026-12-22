# Quick and Dirty Wrapper for Access to GitHub API with Minimalistic Error Handling
# (C) 2025-2026 Cornelius Köpp; For Usage in OpenKNX-Project only

import logging
import os
import sys
import time

import requests


class GitHubClient:
    def __init__(self, base_url="https://api.github.com", org_name="OpenKNX"):
        self.base_url = base_url
        self.org_name = org_name

    def get_response(self, url, allowed_not_found=False):
        response = None
        try:
            headers = {'X-GitHub-Api-Version': '2022-11-28'}
            token = os.environ.get('GITHUB_TOKEN')
            if token and url.startswith(self.base_url + '/'):
                # authenticated: higher rate limit, not shared with other users of the same runner IP
                headers['Authorization'] = f'Bearer {token}'
            response = requests.get(url, headers=headers)
            if response.status_code == 403 and 'X-RateLimit-Reset' in response.headers:
                # Try again 5 seconds after rate limit end
                wait_time = max(0, int(response.headers['X-RateLimit-Reset']) - int(time.time()))
                if wait_time > 60:
                    error_message = f"Rate limit exceeded. Wait time {wait_time}s is too long!"
                    logging.error(error_message)
                    sys.exit(error_message)
                logging.warning(f"Rate limit exceeded. Waiting for {wait_time} seconds.")
                time.sleep(wait_time + 5)
                response = requests.get(url, headers=headers)
            response.raise_for_status()
            return response
        except requests.exceptions.RequestException as e:
            if allowed_not_found and response is not None and response.status_code == 404:
                logging.warning(f"404 Not Found: {url}")
                return None
            error_message = f"Error fetching data from {url}: {e}"
            logging.error(error_message)
            sys.exit(error_message)

    def get_json_response(self, url):
        return self.get_response(url).json()

    def _fetch_org_repos_page(self, repos_list: list, per_page:int=100, page:int=1) -> int:
        logging.info(f"Repo-list: Read page {page} ...")
        repos_url = f"{self.base_url}/orgs/{self.org_name}/repos?per_page={per_page}&type=public&page={page}"
        repos_data = self.get_json_response(repos_url)
        repos_list.extend(repos_data)
        return len(repos_data)

    def get_org_repos(self):
        per_page = 100
        page = 1
        all_repos = []
        while self._fetch_org_repos_page(all_repos, per_page, page) is per_page:
            page += 1
        logging.info(f"Found {len(all_repos)} repos on {page} pages")
        return all_repos
