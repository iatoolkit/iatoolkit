import abc


class SecretProvider(abc.ABC):
    @abc.abstractmethod
    def get_secret(self, company_short_name: str, key_name: str, default: str = None) -> str | None:
        """
        Returns the resolved secret value for the given company and key.
        Implementations may decide how tenant scoping is handled.
        """
        pass

    def get_connection_secret(self, company_short_name: str, key_name: str, default: str = None,
                              *, kind: str = "http") -> str | None:
        """The secret of a connection that the company configured itself: its HTTP tools, its SQL
        sources (`kind="sql"`). Separate from `get_secret` so that an implementation can answer
        these with a narrower set of secrets."""
        return self.get_secret(company_short_name, key_name, default=default)
