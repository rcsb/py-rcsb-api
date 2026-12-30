import logging
import time
import sys
import urllib.parse
import re
from typing import Any, Union, List, Dict, Optional, Tuple, Coroutine
import json
from warnings import warn
import asyncio
import httpx
from tqdm import tqdm
from rcsbapi.data import DATA_SCHEMA
from rcsbapi.config import config
from rcsbapi.const import const

# Detect if running inside Jupyter
if "ipykernel" in sys.modules:
    if sys.version_info < (3, 14, 0):
        try:
            import nest_asyncio
            nest_asyncio.apply()
        except ImportError:
            pass
    else:  # if Python 3.14+
        warn(
            f'\nWARNING: Usage of the Data API module in Jupyter environments has changed starting in Python 3.14+ (you are using {sys.version.split()[0]}).\n'
            'When working in Jupyter with Python 3.14+, `.exec()` calls must be explicitly awaited, e.g.:\n'
            '    from rcsbapi.data import DataQuery\n'
            '    query = DataQuery(input_type="entries", input_ids=[...], return_data_list=[...])\n'
            '    results = await query.exec()\n',
            category=RuntimeWarning,
            stacklevel=0,
        )

logger = logging.getLogger(__name__)


class DataQuery:
    """
    Class for Data API queries.
    """
    def __init__(
        self,
        input_type: str,
        input_ids: Union[List[str], Dict[str, str], Dict[str, List[str]], List[int]],
        return_data_list: List[str],
        add_rcsb_id: bool = True,
        suppress_autocomplete_warning: bool = False
    ):
        """
        Query object for Data API requests.

        Args:
            input_type (str): query input type
                (e.g., "entry", "polymer_entity_instance", etc.)
            input_ids (list or dict): list (or singular dict) of ids for which to request information
                (e.g., ["4HHB", "2LGI"])
            return_data_list (list): list of data to return (field names)
                (e.g., ["rcsb_id", "exptl.method"])
            add_rcsb_id (bool, optional): whether to automatically add <input_type>.rcsb_id to queries. Defaults to True.
        """
        suppress_autocomplete_warning = config.SUPPRESS_AUTOCOMPLETE_WARNING if config.SUPPRESS_AUTOCOMPLETE_WARNING else suppress_autocomplete_warning

        if not isinstance(input_ids, AllStructures):
            if isinstance(input_ids, list):
                if len(input_ids) > config.DATA_API_INPUT_ID_LIMIT:
                    logger.warning("WARNING: More than %d IDs were provided as input. Query may take several minutes to complete.", config.DATA_API_INPUT_ID_LIMIT)
            if isinstance(input_ids, dict):
                for value in input_ids.values():
                    if len(value) > config.DATA_API_INPUT_ID_LIMIT:
                        logger.warning("WARNING: More than %d IDs were provided as input. Query may take several minutes to complete.", config.DATA_API_INPUT_ID_LIMIT)

        self._input_type, self._input_ids = self._process_input_ids(input_type, input_ids)
        self._return_data_list = return_data_list
        #
        # GraphQL query as a string
        self._query: Dict[str, Any] = DATA_SCHEMA.construct_query(
            input_type=self._input_type,
            input_ids=self._input_ids,
            return_data_list=return_data_list,
            add_rcsb_id=add_rcsb_id,
            suppress_autocomplete_warning=suppress_autocomplete_warning
        )
        #
        # JSON response to query, will be assigned after executing
        self._response: Optional[Dict[str, Any]] = None
        #
        # Other request settings
        self._rate_limit_lock = None
        self._last_request_time = time.monotonic()
        self._request_count = 0
        self._request_limit_time_interval = 10  # request rate limits are applied over 10s window
        self._requests_per_window_limit = config.DATA_API_REQUESTS_PER_SECOND * self._request_limit_time_interval

    def _process_input_ids(self, input_type: str, input_ids: Union[List[str], Dict[str, str], Dict[str, List[str]]]) -> Tuple[str, List[str]]:
        """Convert input_type to plural if possible.
        Set input_ids to be a list of ids.
        If using ALL_STRUCTURES, return the id list corresponding to the input type.

        Args:
            input_type (str): query input type
                (e.g., "entry", "polymer_entity_instance", etc.)
            input_ids (Union[List[str], Dict[str, str], Dict[str, List[str]]]): list/dict of ids to request information for

        Returns:
            Tuple[str, List[str]]: returns a tuple of converted input_type and list of input_ids
        """
        # If input_ids is ALL_STRUCTURES, return appropriate list of ids
        if isinstance(input_ids, AllStructures):
            new_input_ids = input_ids.get_all_ids(input_type)
            return (input_type, new_input_ids)

        # Convert _input_type to plural if applicable
        converted = False
        if DATA_SCHEMA._root_dict[input_type][0]["ofKind"] != "LIST":
            plural_type = const.SINGULAR_TO_PLURAL[input_type]
            if plural_type:
                input_type = plural_type
                converted = True

        # Set _input_ids
        if isinstance(input_ids, dict):
            if converted:
                # If converted and input_ids is a dict, join into PDB id format
                if isinstance(input_ids, dict):
                    join_id = ""
                    for k, v in input_ids.items():
                        assert isinstance(v, str)  # for mypy
                        if k in const.ID_TO_SEPARATOR:
                            join_id += const.ID_TO_SEPARATOR[k] + v
                        else:
                            join_id += v

                    input_ids = [join_id]

            else:
                # If not converted, retrieve id list from dictionary
                input_ids = list(input_ids[DATA_SCHEMA._root_dict[input_type][0]["name"]])

        # Normalize entry IDs, but preserve case-sensitive assembly suffixes
        # such as "deposited". Other ID types retain their existing behavior.
        if isinstance(input_ids[0], str):
            if input_type == "assemblies":
                input_ids = [
                    entry_id.upper() + separator + assembly_id
                    for entry_id, separator, assembly_id in (id.partition("-") for id in input_ids)
                ]
            else:
                input_ids = [id.upper() for id in input_ids]

        assert isinstance(input_ids, list)
        return (input_type, input_ids)

    def get_input_ids(self) -> List[str]:
        """get input_ids used to make query

        Returns:
            Union[List[str], Dict[str, List[str]], Dict[str, str]]: input id list or dictionary
        """
        return self._input_ids

    def get_input_type(self) -> str:
        """get input_type used to make query

        Returns:
            str: input_type
                (e.g., "entry", "polymer_entity_instance", etc.)
        """
        return self._input_type

    def get_return_data_list(self) -> List[str]:
        """get return_data_list used to make query

        Returns:
            List[str]: return_data_list
                (e.g., ["rcsb_id", "exptl.method"])
        """
        return self._return_data_list

    def get_query(self) -> str:
        """get GraphQL query

        Returns:
            str: query in GraphQL syntax
        """
        assert isinstance(self._query["query"], str)
        return self._query["query"]

    def get_response(self) -> Union[None, Dict[str, Any]]:
        """get JSON response to executed query

        Returns:
            Dict[str, Any]: JSON object
        """
        return self._response

    def get_editor_link(self) -> str:
        """get url to interactive GraphiQL editor

        Returns:
            str: GraphiQL url
        """
        editor_base_link = str(const.DATA_API_GRAPHIQL_ENDPOINT) + "?query="
        return str(editor_base_link + urllib.parse.quote(str(self._query["query"])))

    def exec(
        self,
        batch_size: int = None,
        progress_bar: bool = False,
        max_retries: int = None,
        retry_backoff: int = None,
        max_concurrency: int = None
    ) -> Union[Dict[str, Any], Coroutine[Any, Any, Dict[str, Any]]]:
        """POST a GraphQL query and get response concurrently using httpx.

        Args:
            batch_size (int, optional): size of ID batches to split up input ID list into and perform sub-requests. Defaults to `config.DATA_API_BATCH_ID_SIZE`. Max value: 1000.
            progress_bar (bool, optional): display a progress bar when executing query. Defaults to False.
            max_retries (int, optional): maximum number of retries to attempt for each individual sub-request (in case of timeouts or errors). Defaults to `config.MAX_RETRIES`.
            retry_backoff (int, optional): delay in seconds to wait for each retry. Defaults to `config.RETRY_BACKOFF`.
            max_concurrency (int, optional): maximum number of sub-requests to run concurrently. Defaults to `config.DATA_API_MAX_CONCURRENT_REQUESTS`.

        Returns:
            Dict[str, Any]: JSON object containing the compiled query result (aggregated across all sub-requests)
            OR:
            Coroutine: If this is run via Jupyter with Python 3.14+, a coroutine is returned which must be awaited
        """
        coro = self._async_exec(batch_size=batch_size, progress_bar=progress_bar, max_retries=max_retries, retry_backoff=retry_backoff, max_concurrency=max_concurrency)

        if "ipykernel" in sys.modules and sys.version_info >= (3, 14, 0):
            return coro
        else:
            result = asyncio.run(coro)
            return result

    async def _async_exec(self, batch_size: int = None, progress_bar: bool = False, max_concurrency: int = None, max_retries: int = None, retry_backoff: int = None) -> Dict[str, Any]:
        """Run the asynchronous batch of requests.
        """
        batch_size = batch_size if batch_size else config.DATA_API_BATCH_ID_SIZE
        if batch_size > const.DATA_API_MAX_BATCH_ID_SIZE:
            raise ValueError(f"Max value for Data API `batch_size` is {const.DATA_API_MAX_BATCH_ID_SIZE} (currently set to {batch_size})")
        max_concurrency = max_concurrency if max_concurrency else config.DATA_API_MAX_CONCURRENT_REQUESTS
        max_retries = max_retries if max_retries else config.MAX_RETRIES
        retry_backoff = retry_backoff if retry_backoff else config.RETRY_BACKOFF

        if len(self._input_ids) > batch_size:
            batched_ids: Union[List[List[str]]] = self._batch_ids(batch_size)
        else:
            batched_ids = [self._input_ids]

        semaphores = asyncio.Semaphore(max_concurrency)

        async with httpx.AsyncClient(timeout=config.API_TIMEOUT) as client:
            tasks = []
            for id_batch in batched_ids:
                query_body = re.sub(r"\[([^]]+)\]", f"{id_batch}".replace("'", '"'), self._query["query"])
                tasks.append(
                    self._submit_request(client, query_body, semaphores, max_retries, retry_backoff)
                )
            if progress_bar:
                results = []
                with tqdm(total=len(tasks)) as pbar:
                    for coro in asyncio.as_completed(tasks):
                        result = await coro
                        results.append(result)
                        pbar.update(1)
            else:
                results = await asyncio.gather(*tasks)

        # Merge results
        response_json: Dict[str, Any] = {}
        for part_response in results:
            if response_json:
                response_json = self._merge_response(response_json, part_response)
            else:
                response_json = part_response

        # Validate data
        if "data" in response_json:
            query_response = response_json["data"][self._input_type]
            if query_response is None or (isinstance(query_response, list) and len(query_response) == 0):
                logger.warning("WARNING: Input produced no results. Check that input IDs are valid.")

        self._response = response_json
        return response_json

    async def _submit_request(self, client: httpx.AsyncClient, query_body: str, semaphores: asyncio.Semaphore, max_retries: int, retry_backoff: int):
        """Submit one batch sub-request, with retry behavior and rate limiting.
        """
        async with semaphores:
            for attempt in range(1, max_retries + 1):
                try:
                    # First check if request rate-limit reached
                    await self._rate_limiter()
                    #
                    # Now perform the actual request
                    response = await client.post(
                        url=const.DATA_API_ENDPOINT,
                        headers={"Content-Type": "application/json", "User-Agent": const.USER_AGENT},
                        json={"query": query_body}
                    )
                    response.raise_for_status()  # Raise an error for bad responses

                    response_json = response.json()
                    self._parse_gql_error(response_json)
                    return response_json

                except (httpx.RequestError, httpx.HTTPStatusError) as e:
                    if attempt == max_retries:
                        logger.error(
                            "Final retry attempt %r failed with exception:\n    %r\n"
                            "Check query and parameters. If issue persists, try reducing 'config.DATA_API_BATCH_ID_SIZE' and/or 'config.DATA_API_MAX_CONCURRENT_REQUESTS'.",
                            attempt,
                            e
                        )
                        raise
                    logger.info("Attempt %r failed: %r. Retrying in %r seconds...", attempt, e, retry_backoff)
                    await asyncio.sleep(retry_backoff)
                    retry_backoff *= 2  # exponential backoff

    async def _rate_limiter(self):
        """Check if request rate-limit has been reached, and if so, sleep until it can be reset.
        """
        lock = await self._get_rate_limit_lock()
        async with lock:
            now = time.monotonic()
            elapsed = now - self._last_request_time
            if elapsed >= self._request_limit_time_interval:
                self._last_request_time = now
                self._request_count = 0
            if self._request_count >= self._requests_per_window_limit:
                sleep_time = self._request_limit_time_interval - elapsed
                if sleep_time > 0:
                    logger.info(
                        "Request rate limit reached (%r requests/ %r seconds). Sleeping for %.1f seconds...",
                        self._requests_per_window_limit,
                        self._request_limit_time_interval,
                        sleep_time
                    )
                    await asyncio.sleep(sleep_time)
                self._last_request_time = time.monotonic()
                self._request_count = 0
            self._request_count += 1

    async def _get_rate_limit_lock(self):
        if self._rate_limit_lock is None:
            self._rate_limit_lock = asyncio.Lock()
        return self._rate_limit_lock

    def _parse_gql_error(self, response_json: Dict[str, Any]) -> None:
        if "errors" in response_json.keys():
            error_msg_list: List[str] = []
            for error_dict in response_json["errors"]:
                error_msg_list.append(error_dict["message"])
                combined_error_msg: str = ""
                for i, error_msg in enumerate(error_msg_list):
                    combined_error_msg += f"{i + 1}. {error_msg}\n"
                raise ValueError(f"{combined_error_msg}.\n\nRun <query object name>.get_editor_link() to get a link to GraphiQL editor with query")

    def _batch_ids(self, batch_size: int) -> List[List[str]]:  # assumes that plural types have only one arg, which is true right now
        """Split queries with large numbers of input_ids into smaller batches

        Args:
            batch_size (int): max size of batches

        Returns:
            List[List[str]]: nested list where each list is a batch of ids
        """
        batched_ids: List[List[str]] = []
        i = 0
        while i < len(self._input_ids):
            count = 0
            batch_list: List[str] = []
            while count < batch_size and i < len(self._input_ids):
                batch_list.append(self._input_ids[i])
                count += 1
                i += 1
            if len(batch_list) > 0:
                batched_ids.append(batch_list)
        return batched_ids

    def _merge_response(self, merge_into_response: Dict[str, Any], to_merge_response: Dict[str, Any]) -> Dict[str, Any]:
        """merge two JSON responses. Used after batching ids to merge responses from each batch.

        Args:
            merge_into_response (Dict[str, Any])
            to_merge_response (Dict[str, Any])

        Returns:
            Dict : merged JSON response, formatted as if it was one request
        """
        combined_response = merge_into_response
        combined_response["data"][self._input_type] += to_merge_response["data"][self._input_type]
        return combined_response


class AllStructures:
    """Class for representing all structures of different `input_types`
    """
    def __init__(self):
        """initialize AllStructures object
        """
        self.ALL_STRUCTURES = self.reload()

    def reload(self) -> Dict[str, List[str]]:
        """Build dictionary of IDs based on endpoints defined in const

        Returns:
            Dict[str, List[str]]: ALL_STRUCTURES object
        """
        ALL_STRUCTURES = {}
        for input_type, endpoints in const.INPUT_TYPE_TO_ALL_STRUCTURES_ENDPOINT.items():
            all_ids: List[str] = []
            for endpoint in endpoints:
                response = httpx.get(endpoint, timeout=60, headers={"User-Agent": const.USER_AGENT}, follow_redirects=True)
                if response.status_code == 200:
                    all_ids.extend(json.loads(response.text))
                else:
                    response.raise_for_status()
                ALL_STRUCTURES[input_type] = all_ids

        return ALL_STRUCTURES

    def get_all_ids(self, input_type: str) -> List[str]:
        """Get all ids of a certain `input_type`

        Args:
            input_type (str): `input_type` string

        Raises:
            ValueError: raise an error if the `input_type` isn't in ALL_STRUCTURES

        Returns:
            List[str]: list of IDS of specified `input_type`
        """
        if input_type in self.ALL_STRUCTURES:
            return self.ALL_STRUCTURES[input_type]
        else:
            raise ValueError(f"ALL_STRUCTURES is not yet available for input_type {input_type}")
