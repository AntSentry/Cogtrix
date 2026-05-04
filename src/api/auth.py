         self.role = role
         """Role string: 'admin', 'superadmin', or 'user'."""
         self.raw_claims = raw_claims
         """Full decoded JWT payload for advanced use."""

     @property
     def is_admin(self) -> bool:
         """True when the user holds the 'admin' or 'superadmin' role."""
         return self.role in ("admin", "superadmin")

     @property
     def is_superadmin(self) -> bool:
         """True when the user holds the 'superadmin' role."""
         return self.role == "superadmin"