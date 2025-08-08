import os
import json
import time
import requests
from typing import List, Dict, Optional, Any
from enum import Enum
import logging
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Load default configuration from environment
def load_list_from_env(env_var: str, default: List[str] = None) -> List[str]:
    """Load a comma-separated list from environment variable."""
    value = os.environ.get(env_var, '')
    if value:
        return [item.strip() for item in value.split(',') if item.strip()]
    return default or []

# CONFIGURATION: Load from environment variables
ALLOWED_DOMAINS = load_list_from_env('ALLOWED_DOMAINS', ['example.com'])
EXCEPTION_EMAILS = load_list_from_env('EXCEPTION_EMAILS', [])


class OutputMode(Enum):
    FULL = "full"
    COMPACT = "compact"


class Region(Enum):
    US = "US"
    EU = "EU"
    AP = "AP"


class UserBulkDeleter:
    """Deletes users from Frontegg API that don't match allowed email domains."""
    
    API_URLS = {
        Region.US: "https://api.us.frontegg.com",
        Region.EU: "https://api.frontegg.com",
        Region.AP: "https://api.ap.frontegg.com"
    }
    
    def __init__(self):
        # Load configuration from environment variables
        self.client_id = os.environ.get('FRONTEGG_CLIENT_ID', '')
        self.api_token = os.environ.get('FRONTEGG_API_TOKEN', '')
        self.tenant_id = os.environ.get('FRONTEGG_TENANT_ID', '')  # Optional: specific tenant
        self.region = Region(os.environ.get('FRONTEGG_REGION', 'EU'))
        
        # Rate limiting configuration
        self.rate_limit_delay = float(os.environ.get('RATE_LIMIT_DELAY', '0.5'))  # seconds
        self.max_retries = int(os.environ.get('MAX_RETRIES', '3'))
        self.page_size = int(os.environ.get('PAGE_SIZE', '200'))
        
        # Validate required configuration
        if not self.client_id or not self.api_token:
            raise ValueError("FRONTEGG_CLIENT_ID and FRONTEGG_API_TOKEN must be set")
        
        self.api_url = self.API_URLS[self.region]
        self.default_headers = {
            "accept": "application/json",
            "content-type": "application/json"
        }
        self.bearer_token = None
    
    def _call_api_with_retry(self, method: str, url: str, payload: Dict = None, 
                             headers: Dict = None, retry_count: int = 0) -> Optional[Dict]:
        """Make API call with exponential backoff retry logic."""
        if headers is None:
            headers = self.default_headers.copy()
        
        try:
            # Apply rate limiting
            time.sleep(self.rate_limit_delay)
            
            logger.debug(f"API Call: {method} {url}")
            
            if method == "GET":
                response = requests.get(url, headers=headers)
            else:
                response = requests.post(url, json=payload, headers=headers)
            
            if response.status_code == 429:  # Rate limited
                if retry_count < self.max_retries:
                    wait_time = (2 ** retry_count) * self.rate_limit_delay
                    logger.warning(f"Rate limited. Waiting {wait_time} seconds before retry...")
                    time.sleep(wait_time)
                    return self._call_api_with_retry(method, url, payload, headers, retry_count + 1)
                else:
                    logger.error("Max retries reached for rate limiting")
                    raise Exception("Max retries reached for rate limiting")
            
            response.raise_for_status()
            return response.json()
            
        except requests.exceptions.RequestException as e:
            logger.error(f"API request failed: {e}")
            if retry_count < self.max_retries:
                wait_time = (2 ** retry_count) * self.rate_limit_delay
                logger.info(f"Retrying after {wait_time} seconds...")
                time.sleep(wait_time)
                return self._call_api_with_retry(method, url, payload, headers, retry_count + 1)
            raise
    
    def authenticate(self) -> str:
        """Authenticate with Frontegg and get vendor JWT token."""
        logger.info("Authenticating with Frontegg...")
        
        response = self._call_api_with_retry(
            "POST",
            f"{self.api_url}/auth/vendor/",
            {"clientId": self.client_id, "secret": self.api_token}
        )
        
        if not response or 'token' not in response:
            raise Exception("Failed to authenticate with Frontegg")
        
        self.bearer_token = response['token']
        logger.info("Authentication successful")
        return self.bearer_token
    
    def get_all_users(self) -> List[Dict[str, Any]]:
        """Retrieve all users with pagination support."""
        if not self.bearer_token:
            self.authenticate()
        
        logger.info("Fetching users...")
        
        headers = {
            **self.default_headers,
            "authorization": f"Bearer {self.bearer_token}"
        }
        
        # Add tenant ID to headers if specified
        if self.tenant_id:
            headers["frontegg-tenant-id"] = self.tenant_id
            logger.info(f"Filtering by tenant ID: {self.tenant_id}")
        
        all_users = []
        
        # Initial request
        url = f"{self.api_url}/identity/resources/users/v3?includeSubTenants=true&_limit={self.page_size}"
        response = self._call_api_with_retry("GET", url, headers=headers)
        
        if not response:
            return []
        
        all_users.extend(response.get('items', []))
        next_link = response.get('_links', {}).get('next', '')
        
        # Pagination
        while next_link:
            logger.info(f"Fetching next page... (Total users so far: {len(all_users)})")
            # Ensure proper URL construction - next_link typically starts with & or ?
            separator = '' if next_link.startswith(('&', '?')) else '&'
            url = f"{self.api_url}/identity/resources/users/v3?includeSubTenants=true{separator}{next_link}"
            response = self._call_api_with_retry("GET", url, headers=headers)
            
            if not response:
                break
            
            all_users.extend(response.get('items', []))
            next_link = response.get('_links', {}).get('next', '')
        
        logger.info(f"Total users fetched: {len(all_users)}")
        return all_users
    
    def filter_users_to_delete(self, users: List[Dict[str, Any]], 
                               allowed_domains: List[str],
                               exception_emails: List[str]) -> List[Dict[str, Any]]:
        """Filter users that don't match allowed email domains, excluding exception emails.
        
        Args:
            users: List of all users
            allowed_domains: List of allowed email domains
            exception_emails: List of specific emails to never delete
        """
        users_to_delete = []
        protected_users = []
        
        for user in users:
            email = user.get('email', '').lower()  # Normalize to lowercase
            
            # Check if this email is in the exception list (never delete these)
            if email in [ex.lower() for ex in exception_emails]:
                protected_users.append(email)
                logger.debug(f"Protecting user {email} (in exception list)")
                continue
            
            # Check if email domain matches any allowed domain
            email_domain = email.split('@')[-1] if '@' in email else ''
            if email_domain and email_domain not in [d.lower() for d in allowed_domains]:
                users_to_delete.append(user)
        
        if protected_users:
            logger.info(f"Protected {len(protected_users)} users from deletion (exception list)")
        
        logger.info(f"Found {len(users_to_delete)} users to delete (not matching allowed domains)")
        return users_to_delete
    
    def delete_user(self, user_id: str) -> bool:
        """Delete a single user by ID."""
        if not self.bearer_token:
            self.authenticate()
        
        headers = {
            **self.default_headers,
            "authorization": f"Bearer {self.bearer_token}"
        }
        
        url = f"{self.api_url}/identity/resources/users/v1/{user_id}"
        
        try:
            response = requests.delete(url, headers=headers)
            time.sleep(self.rate_limit_delay)  # Rate limiting
            
            if response.status_code == 200 or response.status_code == 204:
                return True
            elif response.status_code == 429:  # Rate limited
                logger.warning(f"Rate limited when deleting user {user_id}. Waiting...")
                time.sleep(2 * self.rate_limit_delay)
                return self.delete_user(user_id)  # Retry
            else:
                logger.error(f"Failed to delete user {user_id}: {response.status_code} - {response.text}")
                return False
        except Exception as e:
            logger.error(f"Error deleting user {user_id}: {e}")
            return False
    
    def format_output(self, users: List[Dict[str, Any]], mode: OutputMode) -> Any:
        """Format output based on selected mode."""
        if mode == OutputMode.COMPACT:
            # Compact mode: just email, id and tenant IDs
            compact_output = []
            for user in users:
                compact_output.append({
                    "id": user.get("id"),
                    "email": user.get("email"),
                    "tenantId": user.get("tenantId"),
                    "tenantIds": user.get("tenantIds", [])
                })
            return compact_output
        else:
            # Full mode: return all user data
            return users
    
    def run(self, output_mode: OutputMode = OutputMode.FULL, dry_run: bool = True, 
            allowed_domains: List[str] = None, exception_emails: List[str] = None) -> Dict[str, Any]:
        """Main execution method.
        
        Args:
            output_mode: Output format mode
            dry_run: If True, only shows what would be deleted without actually deleting
            allowed_domains: List of allowed email domains
        """
        try:
            # Use global allowed domains and exceptions if not provided
            if allowed_domains is None:
                allowed_domains = ALLOWED_DOMAINS
            if exception_emails is None:
                exception_emails = EXCEPTION_EMAILS
            
            logger.info(f"Allowed domains: {', '.join(allowed_domains)}")
            logger.info(f"Exception emails: {', '.join(exception_emails) if exception_emails else 'None'}")
            
            # Authenticate
            self.authenticate()
            
            # Get all users
            all_users = self.get_all_users()
            
            # Filter users to delete (those NOT matching allowed domains, excluding exceptions)
            users_to_delete = self.filter_users_to_delete(all_users, allowed_domains, exception_emails)
            
            # Format output for preview
            formatted_output = self.format_output(users_to_delete, output_mode)
            
            deleted_count = 0
            failed_deletions = []
            
            if not dry_run and users_to_delete:
                logger.info(f"Starting deletion of {len(users_to_delete)} users...")
                for user in users_to_delete:
                    user_id = user.get('id')
                    user_email = user.get('email')
                    
                    if user_id:
                        logger.info(f"Deleting user: {user_email} (ID: {user_id})")
                        if self.delete_user(user_id):
                            deleted_count += 1
                            logger.info(f"Successfully deleted: {user_email}")
                        else:
                            failed_deletions.append({
                                "id": user_id,
                                "email": user_email
                            })
                            logger.error(f"Failed to delete: {user_email}")
            
            return {
                "success": True,
                "dry_run": dry_run,
                "allowed_domains": allowed_domains,
                "exception_emails": exception_emails,
                "total_users": len(all_users),
                "users_to_delete_count": len(users_to_delete),
                "deleted_count": deleted_count if not dry_run else 0,
                "failed_deletions": failed_deletions,
                "mode": output_mode.value,
                "data": formatted_output
            }
            
        except Exception as e:
            logger.error(f"Error in user deletion process: {e}")
            return {
                "success": False,
                "error": str(e)
            }


def lambda_handler(event, context):
    """AWS Lambda handler function."""
    # Context is provided by AWS Lambda but not used in this implementation
    _ = context
    # Get parameters from event
    output_mode_str = event.get('output_mode', 'full').lower()
    dry_run = event.get('dry_run', True)  # Default to dry run for safety
    allowed_domains = event.get('allowed_domains', ALLOWED_DOMAINS)
    exception_emails = event.get('exception_emails', EXCEPTION_EMAILS)
    
    try:
        output_mode = OutputMode(output_mode_str)
    except ValueError:
        return {
            'statusCode': 400,
            'body': json.dumps({
                'error': f'Invalid output_mode: {output_mode_str}. Must be "full" or "compact"'
            })
        }
    
    # Create deleter and run
    deleter = UserBulkDeleter()
    result = deleter.run(output_mode, dry_run, allowed_domains, exception_emails)
    
    if result['success']:
        return {
            'statusCode': 200,
            'body': json.dumps(result)
        }
    else:
        return {
            'statusCode': 500,
            'body': json.dumps(result)
        }


def main():
    """Main function for local execution."""
    import argparse
    
    parser = argparse.ArgumentParser(description='Delete users from Frontegg that don\'t match allowed email domains')
    parser.add_argument(
        '--mode', 
        choices=['full', 'compact'], 
        default='compact',
        help='Output mode: full (all user data) or compact (just email and IDs)'
    )
    parser.add_argument(
        '--output', 
        default='deletion_report.log',
        help='Output file path (default: deletion_report.log)'
    )
    parser.add_argument(
        '--dry-run',
        action='store_true',
        default=True,
        help='Perform a dry run without actually deleting users (default: True)'
    )
    parser.add_argument(
        '--execute',
        action='store_true',
        help='Actually execute the deletions (use with caution!)'
    )
    parser.add_argument(
        '--domains',
        nargs='+',
        help='List of allowed email domains (users NOT matching these will be deleted)'
    )
    parser.add_argument(
        '--exceptions',
        nargs='+',
        help='List of specific email addresses to never delete'
    )
    
    args = parser.parse_args()
    
    # Determine if this is a dry run
    dry_run = not args.execute
    
    # Use provided domains and exceptions or defaults from environment
    allowed_domains = args.domains if args.domains else ALLOWED_DOMAINS
    exception_emails = args.exceptions if args.exceptions else EXCEPTION_EMAILS
    
    print(f"\n{'=' * 60}")
    print(f"FRONTEGG USER BULK DELETION TOOL")
    print(f"{'=' * 60}")
    print(f"Mode: {'DRY RUN' if dry_run else '⚠️  LIVE DELETION ⚠️'}")
    print(f"Allowed domains: {', '.join(allowed_domains)}")
    if exception_emails:
        print(f"Exception emails (protected): {', '.join(exception_emails)}")
    print(f"Users NOT matching allowed domains will be {'identified' if dry_run else 'DELETED'}")
    print(f"{'=' * 60}\n")
    
    
    # Create deleter and run
    deleter = UserBulkDeleter()
    result = deleter.run(OutputMode(args.mode), dry_run, allowed_domains, exception_emails)
    
    if result['success']:
        # Write to file
        with open(args.output, 'w') as f:
            f.write(f"User Deletion Report\n")
            f.write(f"{'=' * 50}\n")
            f.write(f"Timestamp: {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"Mode: {'DRY RUN' if dry_run else 'LIVE DELETION'}\n")
            f.write(f"Allowed domains: {', '.join(allowed_domains)}\n")
            if exception_emails:
                f.write(f"Exception emails: {', '.join(exception_emails)}\n")
            f.write(f"Total users scanned: {result['total_users']}\n")
            f.write(f"Users to delete: {result['users_to_delete_count']}\n")
            if not dry_run:
                f.write(f"Users deleted: {result['deleted_count']}\n")
                f.write(f"Failed deletions: {len(result['failed_deletions'])}\n")
            f.write(f"Output mode: {result['mode']}\n")
            f.write(f"{'=' * 50}\n\n")
            f.write(json.dumps(result['data'], indent=2))
            
            if result['failed_deletions']:
                f.write(f"\n\nFailed Deletions:\n")
                f.write(json.dumps(result['failed_deletions'], indent=2))
        
        print(f"\n{'=' * 60}")
        print(f"RESULTS:")
        print(f"{'=' * 60}")
        print(f"✅ Total users scanned: {result['total_users']}")
        print(f"📊 Users {'to delete' if dry_run else 'targeted'}: {result['users_to_delete_count']}")
        
        if not dry_run:
            print(f"✅ Users deleted: {result['deleted_count']}")
            if result['failed_deletions']:
                print(f"❌ Failed deletions: {len(result['failed_deletions'])}")
        
        print(f"📄 Report written to: {args.output}")
        
        # Print summary of users to delete/deleted
        if args.mode == 'compact' and result['data']:
            print(f"\n{'Users to delete:' if dry_run else 'Processed users:'}")
            for user in result['data'][:10]:  # Show first 10
                print(f"  - {user['email']} (ID: {user['id']})")
            if len(result['data']) > 10:
                print(f"  ... and {len(result['data']) - 10} more")
        
        if dry_run and result['users_to_delete_count'] > 0:
            print(f"\n💡 To execute the deletion, run with --execute flag")
            print(f"⚠️  Please review the report carefully before executing!")
    else:
        print(f"❌ Error: {result['error']}")
        exit(1)


if __name__ == "__main__":
    main()