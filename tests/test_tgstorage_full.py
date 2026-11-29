import os
import sys
import time
import shutil
import unittest
from pathlib import Path

# Add parent directory to path
sys.path.insert(0, str(Path(__file__).parent.parent.resolve()))

import token_backup_manager as tbm

class TestTgstorageInteractive(unittest.TestCase):
    def setUp(self):
        # Create test users
        self.user1 = tbm.create_token("test_alpha_user", max_limit_gb=2.0)
        self.user2 = tbm.create_token("test_beta_user", max_limit_gb=5.0)

    def test_token_creation(self):
        self.assertIsNotNone(self.user1)
        self.assertEqual(self.user1["name"], "test_alpha_user")
        self.assertTrue(self.user1["token"].startswith("bk_tok_"))
        
        # Fetch by string
        tok_obj = tbm.get_token_by_str(self.user1["token"])
        self.assertEqual(tok_obj["name"], "test_alpha_user")

    def test_limit_modification(self):
        updated = tbm.set_token_limit("test_alpha_user", 10.0)
        self.assertEqual(updated["max_limit_bytes"], 10 * 1073741824)
        
        # Verify from database
        tok_obj = tbm.get_token_by_name("test_alpha_user")
        self.assertEqual(tok_obj["max_limit_bytes"], 10 * 1073741824)

    def test_user_isolation_and_caching(self):
        # Create dummy file for user alpha
        test_file_alpha = Path("/tmp/alpha_data.bin")
        test_file_alpha.write_bytes(b"ALPHA SECRET BACKUP CONTENT")
        
        # Store in cache for user alpha
        cached_path_alpha = tbm.store_in_cache("test_alpha_user", "alpha_data.bin", str(test_file_alpha))
        self.assertTrue("test_alpha_user" in cached_path_alpha)
        self.assertTrue(os.path.exists(cached_path_alpha))
        
        # Retrieve cached file for alpha
        path_retrieved, is_valid = tbm.get_cached_file("test_alpha_user", "alpha_data.bin")
        self.assertTrue(is_valid)
        self.assertEqual(path_retrieved, cached_path_alpha)
        
        # Ensure beta user cannot access alpha user's cached file
        beta_retrieved, beta_valid = tbm.get_cached_file("test_beta_user", "alpha_data.bin")
        self.assertFalse(beta_valid)
        self.assertIsNone(beta_retrieved)
        
        # Clean up dummy file
        if test_file_alpha.exists():
            test_file_alpha.unlink()

    def test_disk_cache_cleaner(self):
        stats = tbm.get_cache_stats()
        self.assertIn("cache_files", stats)
        self.assertIn("disk_used_gb", stats)
        
        # Force disk clean check with very low threshold (0.000001 GB) to test cleanup logic
        clean_res = tbm.clean_disk_cache_if_needed(threshold_gb=0.000001)
        self.assertIn("deleted_count", clean_res)

if __name__ == "__main__":
    unittest.main()
