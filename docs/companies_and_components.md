# Understanding and Configuring a Company in IAToolkit

## 1. The "Company" Concept

IAToolkit is a multi-tenant framework designed to serve multiple, isolated "Companies" 
(or projects) from a single core application. A **Company** is the central concept for 
this isolation. 
It is a self-contained Python module that encapsulates all the specific data, logic, 
branding, and context required for the AI to operate within a particular business domain.

This modular approach allows you to create highly customized AI agents for different 
clients or internal department projects, each with its own unique knowledge and capabilities, 
without them interfering with one another.

### Anatomy of a Company Module

Each Company module is a self-contained directory that encapsulates all company-specific 
resources—from configuration and AI context to prompt templates and sample data. 

The structure below shows the organization of a typical company module, 
using `sample_company` as the reference implementation:

```text
companies/
├── sample_company/                   # Reference implementation of a Company module
│   ├── config/                       # Company configuration files (YAML)
│   │   ├── company.yaml              # Main configuration: LLM, data sources, tools, branding, RAG
│   │   ├── onboarding_cards.yaml     # Onboarding/help cards shown in the UI
│   │   └── help_content.yaml         # Help and documentation content for this company
│   │
│   ├── context/                      # Static domain knowledge (Markdown files)
│   │   ├── company_overview.md       # High-level description of the company
│   │   ├── business_rules.md         # Business rules and policies
│   │   ├── procedures.md             # Operational procedures
│   │   └── faqs.md                   # Frequently asked questions
│   │
│   ├── schema/                       # Data model schemas (one YAML per table/entity)
│   │   ├── customers.yaml            # Schema for the "customers" table
│   │   ├── orders.yaml               # Schema for the "orders" table
│   │   ├── products.yaml             # Schema for the "products" table
│   │   └── employee_territories.yaml # Schema for the "employee_territories" table
│   │
│   ├── prompts/                      # Jinja2 prompt templates used by the LLM
│   │   ├── analisis_ventas.prompt    # Sales analysis prompt
│   │   ├── supplier_report.prompt    # Supplier report prompt
│   │   └── analisis_despachos.prompt # Shipment analysis prompt
│   │
│   ├── templates/                    # Company-specific HTML templates (optional)
│   │   └── custom_page.html          # Example of a custom page for this company
│   │
│   └── sample_company.py             # Python entry point (class SampleCompany)```
```
In detail, each folder plays a specific role:

- **`config/`**  
  Contains the declarative configuration for the company.  
  - `company.yaml`: the main file that defines the LLM, data sources, tools, branding, RAG, etc.  
  - `onboarding_cards.yaml`: onboarding content for the UI (welcome cards, first steps).  
  - `help_content.yaml`: texts and sections for the company’s help system.

- **`context/`**  
  Markdown files with the static domain knowledge:  
  - `company_overview.md`: high-level description of the company.  
  - `business_rules.md`: business rules and internal policies.  
  - `procedures.md`: standard operating procedures.  
  - `faqs.md`: frequently asked questions.  
  Everything you place here is used to build the company’s system prompts.

- **`schema/`**  
  YAML files that describe the structure of the tables (or entities) relevant to the LLM:  
  - One file per table (e.g., `customers.yaml`, `orders.yaml`).  
  - Each file documents columns, types, relationships, and natural-language descriptions.  
  This helps the model generate correct SQL and “understand” your data model.

- **`prompts/`**  
  Jinja2 templates (`.prompt`) that define structured, multi-step prompts:  
  - For example, `analisis_ventas.prompt` can contain complex instructions and output format.  
  These templates are referenced from `company.yaml` and used both by the UI and the prompt engine.

- **`templates/`**  
  Company-specific HTML templates used by Flask:  
  - Customized pages, special views, additional screens for that company.  
  This allows you to have a differentiated UI beyond just color branding.

- **`sample_company.py`**  
  The Python module that defines the company’s main class (e.g., `SampleCompany`) inheriting from `BaseCompany`.  
  This is where you can customize company-specific logic, register custom tools, extra CLI commands, etc.
---

## 2. Creating a New Company

To create a new company, you can scaffold it from the `sample_company` template:

1. **Duplicate the Folder**: In the `companies/` directory, copy `sample_company` and rename the copy to `my_company`.

2. **Rename the Core File**: Inside `companies/my_company/`, rename `sample_company.py` to `my_company.py`.

3. **Update the Class Name**: Open `my_company.py` and change the class name from `SampleCompany` to `MyCompany`.

4. **Update the Configuration**: Edit `companies/my_company/config/company.yaml` and update all the configuration values according to your needs.

5. **Register the New Company**: Open `app.py` and add the following lines:

```python
from iatoolkit.iatoolkit import IAToolkit
from iatoolkit.company_registry import register_company
from companies.sample_company.sample_company import SampleCompany
from companies.my_company.my_company import MyCompany


def create_app():
    # IMPORTANT: companies must be registered before creating the IAToolkit
    register_company('sample_company', SampleCompany)
    register_company('my_company', MyCompany)


    # create the IAToolkit and Flask instance
    toolkit = IAToolkit()
    return toolkit.create_iatoolkit()

app = create_app()

```

6. **Add Context and Resources**:
   - Place Markdown files in `companies/my_company/context/`
   - Add schema files to `companies/my_company/schema/`
   - Create prompt templates in `companies/my_company/prompts/`

---

## 3. The `company.yaml` Configuration File

The `company.yaml` file is the central configuration hub for your AI assistant. 
It declaratively defines all aspects of your company's behavior, from LLM selection and 
database connections to UI branding and knowledge base sources. 
The diagram below illustrates the complete structure and hierarchy of the configuration file:

```text
company.yaml
│
├── General Information            # Company identity and default LLM
│   ├── id                         # Unique company identifier (company_short_name, used in URLs and routing)
│   ├── name                       # Human-readable company name shown in the UI
│   ├── locale                     # Default locale/language (e.g., es_ES, en_US)
│   └── llm                        # Primary LLM configuration for this company
│       ├── model                  # LLM model name (e.g., gpt-5.2, gemini-pro)
│       └── api-key                # Env var name that stores the LLM provider API key
│
├── Embedding Provider            # Vector embeddings for semantic search
│   ├── provider                  # Embedding provider (openai or huggingface)
│   ├── model                     # Embedding model name (e.g., text-embedding-ada-002)
│   └── api_key_name              # Env var name that stores the embedding API key
│
├── Data Sources                   # Structured data sources (SQL databases)
│   └── sql[]                      # List of SQL data source definitions
│       ├── database               # Logical name for this database
│       ├── schema                 # name of the schema within the database
│       ├── connection_string_env  # Env var name with the DB connection URI
│       ├── description            # Natural-language description of what this DB contains
│       ├── include_all_tables     # If true, auto-load all tables from this DB
│       ├── exclude_tables[]       # List of table names to ignore globally
│       ├── exclude_columns[]      # Columns to hide from all tables by default
│       └── tables{}               # Per-table overrides and custom metadata
│           ├── schema_name        # Optional custom schema name exposed to the LLM
│           ├── exclude_columns[]  # Columns to hide for this specific table
│           └── description        # Table-specific description to guide query generation
│
├── Tools (Functions)             # Custom actions the LLM can invoke
│   └── []                        # List of tool/function definitions
│       ├── function_name         # Internal name used by the LLM to call the tool
│       ├── description           # When/why the LLM should use this tool
│       └── params                # Input schema (OpenAPI-style) for tool arguments
│
├── Prompts                       # Predefined prompts exposed in the UI
│   ├── prompt_categories[]       # List of categories for grouping prompts in the UI
│   └── prompts[]                 # List of individual prompt configurations
│       ├── category              # Category this prompt belongs to
│       ├── name                  # Internal prompt identifier (matches .prompt file)
│       ├── description           # User-facing description in the UI
│       ├── order                 # Display order within its category
│       └── custom_fields[]       # Extra input fields shown in the UI for this prompt
│
├── Parameter                     # Miscellaneous company-specific settings
│   ├── cors_origin[]             # Allowed origins for browser-based access (CORS)
│   ├── user_feedback{}           # Configuration for collecting user feedback (channel, target)
│   ├── verify_account            # Enable or disable the account verification flow when signup
│   ├── chat_streaming            # Live chat turn (default true; false waits for the whole answer)
│   └── external_urls{}           # External URLs (e.g., logout redirects, portals)
│
├── mail_provider                 # email configuration
│   ├── provider                  # define an email provider (iatoolkit_mail or smtp)
│   ├── sender_email              # sender email address
│   ├── sender_name               # sender name
│   └── iatoolkit_mail            # default IAToolkit mail configuration
│       └── brevo_api             # api-key for brevo mail
│
├── Branding                      # Visual customization for this company
│   ├── header_background_color   # Header background color (hex)
│   ├── header_text_color         # Header text color (hex)
│   ├── brand_primary_color       # Primary brand color used across the UI
│   └── brand_secondary_color     # Secondary brand color used across the UI
│
├── Help Files                    # Configuration for in-app help content
│   ├── onboarding_cards          # YAML file with onboarding/tutorial cards
│   └── help_content              # YAML file with help topics and descriptions
│
└── Knowledge Base (RAG)          # Unstructured documents for RAG
    ├── connectors{}              # How to access document storage per environment
    │   ├── development           # Dev connector (usually type: local)
    │   └── production            # Prod connector (usually type: s3 with bucket/prefix)
    └── document_sources{}        # Logical groups of documents to index
        └── [source_name]         # e.g., supplier_manuals, employee_contracts
            ├── path              # Filesystem or S3 path where documents are stored
            └── metadata{}        # Static metadata applied to all docs from this source
```

The configuration file for the Sample Company can be 
found at **[`companies/sample_company/config/company.yaml`](../companies/sample_company/config/company.yaml)**

In the following sections, we'll walk through each component of the `company.yaml` file 
in detail, explaining its purpose, available options, and best practices. 
By understanding these building blocks, you'll be able to fully customize your 
AI assistant to meet your specific business requirements.

### 3.1 General Information

This section establishes the core identity of your company within IAToolkit. 
Here you define the unique identifier that will be used in URLs and routing, 
the display name shown to users, and the default language/locale for the interface.
Most importantly, this is where you specify which Large Language Model (LLM) your AI 
assistant will use for reasoning and generating responses. 
The LLM configuration includes both the model name and a reference to the environment 
variable that securely stores your API key.
```yaml
# General Company Information
id: "sample_company"
name: "Sample Company"
locale: "es_ES"
llm:
  model: "gpt-5.2"
  api-key: "OPENAI_API_KEY"
```

*   **`id`**: A unique, lowercase string identifier used in URLs and internal lookups.
*   **`name`**: The full, user-facing name of the company.
*   **`locale`**: The default language and region for internationalization (i18n).
*   **`llm`**:
    *   **`model`**: The specific LLM to use for chat and tool execution (e.g., `gpt-4`, `gemini-pro`).
    *   **`api-key`**: The **name of the environment variable** that holds the API key for the LLM provider.


### 3.2 Data Sources (SQL)

This is one of the most powerful features of IAToolkit: the ability to connect your 
AI directly to your corporate databases. 
In this section, you declaratively define which databases the AI can access, 
along with metadata that helps the LLM understand when and how to query them. 
The framework supports automatic table discovery, meaning it can inspect your 
database schema and make all tables available to the AI with minimal configuration. 
You also have fine-grained control to exclude sensitive tables or columns, 
and you can provide custom descriptions to guide the AI toward better query generation. 
This zero-code approach to database integration is what enables natural language to 
SQL translation without manual schema mapping.
```yaml
# Data Sources
data_sources:
  sql:
    - database: "sample_database"
      schema: "sample_db"
      connection_string_env: "SAMPLE_DATABASE_URI"
      description: |
        This is Sample Company’s main database.
        It contains all of the company’s commercial and operational information.
        It is the primary source for answering questions about sales, shipments, 
        purchase orders, employees, countries, and territories.

      # Loads all the databases tables automatically
      include_all_tables: true
      # ...but ignore these specific tables
      exclude_tables:
        - "test_table"
        - "logs"
        
      # exclude these columns from all tables
      exclude_columns: [ 'created', 'updated' ]
      
      # The service will use this section to add details to the tables
      # that were automatically loaded using include_all_tables.
      tables:
        employee_territories:
          # For this table use a custom squema name.
          schema_name: "employee_territory"

        orders:
          # For the orders table, ignore the global exclude_columns list
          # and use this:
          exclude_columns: [ 'internal_notes', 'processing_id' ]

        products:
          # For the products table, there are no overrides, but we can
          # add a description if we want.
          description: "Catálogo de productos de la compañía."
```

*   **`database`**: A logical name for this database.
*   **`schema`**: The name of a schema within this database (postgres only)
*   **`connection_string_secret_ref`**: Preferred secret reference for the database URI (resolved through `SecretProvider`).
*   **`connection_string_env`**: Legacy alias for `connection_string_secret_ref` (still supported).
*   **`description`**: A crucial high-level summary that helps the AI understand when to use this database.
*   **`include_all_tables`**: If `true`, IAToolkit will automatically inspect the database and load all table schemas.
*   **`exclude_tables`**: Global rules to hide specific tables from the AI.
*   **`exclude_columns`**: Global rules to hide specific columns from all tables.
*   **`tables`**: An optional block to provide table-specific overrides:
    *   **`schema_name`**: Use a custom schema name for this table.
    *   **`exclude_columns`**: Override the global exclude_columns for this specific table.
    *   **`description`**: Provide a more detailed description for this table.

### 3.3 Tools (Functions)

Tools (also called functions or actions) extend your AI assistant's capabilities beyond 
simple conversation. They are custom operations that the LLM can invoke to perform 
specific tasks—from searching documents and querying databases to sending emails, 
generating reports, or calling external APIs. In this section, 
you declare what tools are available to your AI, along with clear descriptions 
that help the LLM understand when each tool should be used. 
The parameter schemas follow the OpenAPI standard, ensuring type safety and providing 
the LLM with precise information about what inputs each tool expects. 
This declarative approach means you can add powerful capabilities to your assistant
without complex integration code—just define the tool in YAML and implement its logic 
in Python.


```yaml
# Tools (Functions)
# Defines the custom actions the LLM can take, including their parameters.
tools:
  - function_name: "document_search"
    description: "Busquedas sobre documentos: manuales, contratos de trabajo de empleados, manuales de procedimientos, y documentos legales."
    params:
      type: "object"
      properties:
        query:
          type: "string"
          description: "Texto o pregunta a buscar en los documentos."
      required: ["query"]
```

*   **`function_name`**: The name of the function the LLM will invoke. This maps to a function you implement in your Company's Python code.
*   **`description`**: A clear, natural language description telling the AI *when* and *why* it should use this tool.
*   **`params`**: An OpenAPI-style schema defining the parameters the function accepts.

#### 3.3.1 HTTP Tools (GUI/API first)

For GUI-managed tools, you can create `tool_type: HTTP` tools using `POST /<company>/api/tools`.
In this mode, the tool definition is stored in database (`iat_tools`) and executed by the HTTP dispatcher.

Minimum payload for a HTTP tool:

```json
{
  "name": "http_orders",
  "description": "Fetches order details from external API",
  "tool_type": "HTTP",
  "parameters": {
    "type": "object",
    "properties": {
      "order_id": { "type": "integer" }
    },
    "required": ["order_id"]
  },
  "execution_config": {
    "version": 1,
    "request": {
      "method": "GET",
      "url": "https://api.example.com/orders/{order_id}",
      "path_params": { "order_id": "order_id" }
    }
  }
}
```

`execution_config` supports:
- `request`: `method`, `url`, optional `path_params`, `query_params`, `headers`, `timeout_ms`, `body`.
- `auth`: `none`, `bearer`, `api_key_header`, `api_key_query`, `basic` (by secret references).
- `response`: `mode`, `extract_path`, `success_status_codes`, `max_response_bytes`.
- `security.allowed_hosts`: optional per-tool host allowlist.
- `security.allow_private_network`: optional per-tool opt-in for private network targets.

Security defaults:
- only absolute HTTPS URLs are allowed by default.
- private IP targets are blocked unless `security.allow_private_network: true` is set.
- `http://` URLs are only allowed for private-network tools, and only when the resolved target is private.
- localhost, loopback, link-local, reserved, multicast, and unspecified IP targets remain blocked.
- HTTP tools do not follow redirects automatically.
- you can define company-level allowlist in `parameters.http_tools.allowed_hosts`.
- when `security.allow_private_network: true` is set, the tool does not inherit the company-level HTTP-tool allowlist. A per-tool `security.allowed_hosts` can still be provided if you want to restrict that specific tool.

Private network example:

```json
{
  "name": "http_internal_status",
  "description": "Fetches status from an internal API",
  "tool_type": "HTTP",
  "parameters": {
    "type": "object",
    "properties": {}
  },
  "execution_config": {
    "version": 1,
    "request": {
      "method": "GET",
      "url": "http://10.0.0.8:8080/status"
    },
    "security": {
      "allow_private_network": true
    }
  }
}
```

### 3.4 Prompts

Prompts are pre-configured, reusable conversation starters that appear in your 
application's user interface. They serve as guided entry points for common tasks,
helping users get started quickly without needing to know exactly what to ask. 
This section allows you to organize prompts into categories and define custom 
input fields for each one. For example, a "Sales Analysis" prompt might include 
date pickers for selecting a time range, or a "Supplier Report" prompt might have 
a text field for entering a supplier ID. These structured prompts combine the power 
of your custom Jinja2 templates (stored in the `prompts/` directory) with a 
user-friendly UI, making complex multi-step tasks accessible to non-technical users.


```yaml
# Prompts
# Defines the ordered list of categories and the prompts available in the UI.
prompt_categories:
  - "General"
  - "Análisis Avanzado"     # sample for adding more categories

prompts:
  - category: "General"     # assign this prompt to the category "General"
    name: "analisis_ventas"
    description: "Analisis de ventas"
    order: 1
  - category: "General"
    name: "supplier_report"
    description: "Análisis de proveedores"
    order: 2
    custom_fields:
      - data_key: "supplier_id"
        label: "Identificador del Proveedor"
  - category: "General"
    name: "analisis_despachos"
    description: "Analisis de despachos"
    order: 3
    custom_fields:
      - data_key: "init_date"
        label: "Fecha desde"
        type: "date"
      - data_key: "end_date"
        label: "Fecha hasta"
        type: "date"
```
*   **`prompt_categories`**: Defines the groups for organizing prompts in the UI.
*   **`prompts`**: A list of available prompts.
    *   **`category`**: The category this prompt belongs to.
    *   **`name`**: The internal identifier for the prompt (should match a `.prompt` file in the `prompts/` directory).
    *   **`description`**: User-facing description displayed in the UI.
    *   **`order`**: Display order within its category.
    *   **`custom_fields`**: Defines additional input fields that will be displayed in the UI for this prompt:
        *   **`data_key`**: The parameter name that will be passed to the prompt template.
        *   **`label`**: User-facing label for the field.
        *   **`type`**: Field type (e.g., `"text"`, `"date"`).

### 3.5 Company-specific Parameters

This section acts as a flexible storage area for any custom configuration parameters 
your company might need. It's a key-value map where you can define company-specific 
settings that don't fit into the other structured sections.
This flexibility ensures that IAToolkit can adapt to unique requirements without 
requiring framework modifications.

```yaml
# Company-specific Parameters
# These parameters are used by the company code to customize its behavior.
parameters:
  # Enable or disable the account verification flow when signup
  verify_account: false      # IMPORTANT! in production recommend to set to true

  # The chat shows the turn live: tools and reasoning for every model, the answer
  # as it is written for OpenAI and OpenRouter. On by default; false waits for the
  # whole answer.
  # chat_streaming: false

  # This configuration is for receiving the user feedback from the chat modal window
  user_feedback:
    channel: "email"
    destination: "fernando.libedinsky@gmail.com"

  # CORS (Cross-Origin Resource Sharing) origins for the API: USUALLY YOUR COMPANY DOMAIN AND THE PORTAL DOMAIN
  cors_origin:
    - "https://portal-interno.empresa_de_ejemplo.cl"

  # External URLs for the login and logout buttons
  external_urls:
    logout_url: ""

  # Optional host allowlist for HTTP tools (GUI/API tools with tool_type=HTTP)
  http_tools:
    allowed_hosts:
      - "api.example.com"
      - "*.partner.com"
```

### 3.5.1 Web Search

`web_search` is a dedicated top-level section used by the built-in system tool `iat_web_search`.
It defines provider selection and provider-specific credentials/settings.

```yaml
web_search:
  enabled: true
  provider: "brave"
  max_results: 5
  timeout_ms: 10000
  providers:
    brave:
      api_base_url: "https://api.search.brave.com/res/v1/web/search"
      secret_ref: "BRAVE_SEARCH_API_KEY"
```

Notes:
- `provider` currently supports `brave`.
- `secret_ref` is resolved via the configured `SecretProvider`.
- `max_results` can be overridden per tool call using the `n_results` argument.

### 3.6 Knowledge Base (RAG)

This section enables one of the most valuable AI capabilities: the ability to answer 
questions based on your organization's private documents. 
Here you define where your unstructured documents (PDFs, Word files, text files, etc.) 
are stored and how they should be organized. The system automatically handles the complex 
process of chunking documents, generating embeddings, 
and storing them in a vector database for fast semantic search. 
You can configure different storage connectors for different environments 
(local files for development, S3 for production), and you can organize documents 
into logical groups with metadata tags that enable filtered searches. 
This Retrieval-Augmented Generation (RAG) capability transforms your static 
documents into an interactive knowledge base that your AI can query and reason over.

```yaml
# Knowledge Base (RAG)
# Defines the sources of unstructured documents for indexing.
knowledge_base:
  # Global parsing provider fallback for document ingestion
  # Supported: auto, docling, basic
  parsing_provider: "auto"

  # Collections can be defined as strings (legacy) or objects.
  # Object format allows setting a default parser per collection.
  collections:
    - name: "supplier_manual"
      parser_provider: "docling"
    - name: "employee_contract"
      parser_provider: "basic"

  # Connectors
  # Defines how to connect to the document storage for different environments.
  # El comando 'load' usará el conector apropiado según el FLASK_ENV.
  connectors:
    development:
      type: "local"
    production:
      type: "s3"
      bucket: "iatoolkit"
      prefix: "sample_company"

  # Document Sources
  # A map defining the logical groups of documents to be indexed.
  # Cada clave es un tipo de fuente, que contiene su ubicación y metadatos.
  document_sources:
    supplier_manuals:
      path: "companies/sample_company/sample_data/supplier_manuals"
      # Metadatos que se aplicarán a todos los documentos de esta fuente.
      metadata:
        type: "supplier_manual"

    employee_contracts:
      path: "companies/sample_company/sample_data/employee_contracts"
      metadata:
        type: "employee_contract"
```
*   **`connectors`**: Defines where to find the documents depending on the environment (`development` vs. `production`). This allows you to test with local files and use cloud storage like S3 in production.
    *   **`development`**: Typically uses `type: "local"` to read from the local filesystem.
    *   **`production`**: Typically uses `type: "s3"` for AWS S3 storage, requiring bucket name, prefix, and AWS credentials from environment variables.

*   **`document_sources`**: A map of logical document groups. Each source has:
    *   **`path`**: The local or S3 path where the documents are located.
    *   **`metadata`**: Key-value pairs attached to each indexed document. They are searchable with `metadata_filter`.
      API/UI calls can send dict format, for example:
      `{"type": "employee_contract"}` (document metadata),
      `{"chunk.source_type": "table"}` (chunk metadata in text search),
      `{"image.caption_text": "total amount"}` (image metadata in visual search).
      LLM tool calls must send list format:
      `[{"key":"doc.type","value":"invoice"},{"key":"chunk.source_type","value":"table"}]`.
      By default, unprefixed keys are resolved as document metadata, except canonical parser keys such as `source_type`, `page`, `page_start`, `page_end`, `section_title`, `table_index`, `image_index`, and `caption_text`, which resolve to chunk/image metadata depending on the search mode.
*   **`parsing_provider`**: Global default parser for document ingestion. `auto` selects `docling` when available and supported, with fallback to `basic`.
*   **`collections`**: Optional logical groups. The object format supports `parser_provider` per collection. Legacy list-of-strings remains supported for backward compatibility.
---

### 3.7 Branding

One of IAToolkit's most powerful multi-tenant features is the ability to fully 
customize the look and feel of the interface for each company. 
In this section, you define the color scheme that will be applied throughout 
the user interface—from headers and buttons to text and backgrounds. 
This allows you to create white-labeled experiences where each client or 
department sees an interface that matches their brand identity. 
All customization is done through simple hexadecimal color values, 
with no front-end coding required. The system automatically applies 
these colors to all UI components, ensuring a consistent branded experience.

```yaml
# Branding and Content Files
branding:
  header_background_color: "#4C6A8D"
  header_text_color: "#FFFFFF"
  brand_primary_color: "#4C6A8D"
  brand_secondary_color: "#9EADC0"
  brand_text_on_primary: "#FFFFFF"
  brand_text_on_secondary: "#FFFFFF"
```
All colors are specified in hexadecimal format. These values control various UI elements, allowing each company to have its own visual identity.

### 3.8 Embedding Provider

Embeddings are numerical representations of text that enable semantic search capabilities. 
This section configures which embedding model your company will use to convert documents and queries into vectors for similarity matching. IAToolkit supports multiple providers, allowing you to choose between OpenAI's models (offering high quality at a cost) or HuggingFace's open-source alternatives (offering flexibility and potential cost savings). The embedding provider works behind the scenes to power your document search and RAG (Retrieval-Augmented Generation) features. Note that you can use a different provider for embeddings than you use for your main LLM.
```yaml
# Embeddings: supported only openai and huggingface. only one at a atime
embedding_provider:
  provider: "openai"
  model: "text-embedding-ada-002"
  api_key_secret_ref: "OPENAI_API_KEY"    # preferred
  api_key_name: "OPENAI_API_KEY"          # legacy alias
```
*   **`provider`**: The embedding service. Currently supports `openai` and `huggingface`.
*   **`model`**: The specific embedding model to use.
*   **`api_key_secret_ref`**: Preferred secret reference for the embedding API key.
*   **`api_key_name`**: Legacy alias for `api_key_secret_ref`.

**Alternative configuration for HuggingFace:**
```yaml
embedding_provider:
  provider: "huggingface"
  model: "sentence-transformers/all-MiniLM-L6-v2"
  api_key_secret_ref: "huggingface_token" # preferred
  api_key_name: "huggingface_token"       # legacy alias
```
## 3.9 Mail Provider Configuration

IAToolkit includes a flexible system for sending emails, which is essential for features like user registration, 
password resets, and notifications. 
The `mail_provider` section in `company.yaml` allows you to define how emails should be sent for each company.

```yaml
# Email / Mail Provider configuration
mail_provider:
  # current provider to use:
  provider: "iatoolkit_mail"

  # For mails sent from the Company, default sender email and name.
  sender_email: "sample_ia@iatoolkit.com"
  sender_name: "Sample Company IA"

  iatoolkit_mail:
    api_key_secret_ref: "BREVO_API_KEY"

  smtp:
    host_secret_ref: "SMTP_HOST"
    port_secret_ref: "SMTP_PORT"
    username_secret_ref: "SMTP_USERNAME"
    password_secret_ref: "SMTP_PASSWORD"
    use_tls_secret_ref: "SMTP_USE_TLS"
    use_ssl_secret_ref: "SMTP_USE_SSL"
```

#### Key Parameters

*   **`provider`**: Specifies which email service to use. The currently supported options are:
    *   `"iatoolkit_mail"`: Default IAToolkit-managed mail provider, currently backed by Brevo.
    *   `"smtp"`: For sending emails through a standard SMTP server (e.g., Gmail, SendGrid, or a corporate mail server).
*   **`sender_email`**: Optional. If omitted, IAToolkit uses `<company_short_name>@iatoolkit.com`.
*   **`sender_name`**: Optional. If omitted, IAToolkit uses the company `name`.

#### Provider-Specific Blocks

*   **`iatoolkit_mail`**: This block is used when `provider` is set to `"iatoolkit_mail"`.
    *   **`api_key_secret_ref`**: Secret reference for the provider API key.

*   **`smtp`**: This block is used when `provider` is set to `"smtp"`.
    *   `host_secret_ref`: SMTP server hostname (e.g., `smtp.gmail.com`).
    *   `port_secret_ref`: Secret reference for the SMTP port (e.g., `587`).
    *   `username_secret_ref`: Secret reference for the SMTP username.
    *   `password_secret_ref`: Secret reference for the SMTP password or app-specific password.
    *   `use_tls_secret_ref` / `use_ssl_secret_ref`: Secret references to control transport security. Set the resolved value to `"true"` to enable them.

By separating the configuration from the secrets, you can safely commit `company.yaml` to version control while keeping your sensitive credentials secure in the `.env` file.

### 3.10 Help Files

User assistance and onboarding are critical for adoption. 
This section points to additional YAML files that contain structured content 
for help systems, onboarding tutorials, and contextual assistance. 
These files allow you to create rich, interactive help experiences—such as 
step-by-step onboarding cards that guide new users through the system, 
or context-sensitive help content that appears when users need assistance. 
By keeping this content in separate, structured files, you can easily update 
help documentation without touching code, and even localize it for different languages.

```yaml
# Help files
help_files:
  onboarding_cards: "onboarding_cards.yaml"
  help_content: "help_content.yaml"
```

These files should be located in the company's `config/` directory.

## 4. Best Practices

## 4.1 Integrating with Company-Specific Repositories in Github

Our recommendation is to structure your project so that the **IAToolkit** framework 
acts as an external dependency, while all code specific to your company (or client) resides in its own 
dedicated GitHub repository.

This approach is ideal for:
*   **Agencies or consultants** managing multiple clients, each with their own repository.
*   **Large organizations** wanting to keep code for different departments in separate repositories.
*   **Isolated deployments** where each IAToolkit instance should only be aware of a single company.
 
See the **[deployment guide](./deployment_guide.md)** for more details.

### 4.2 Organizing Context Files

Structure your context files logically. For example:
- `context/company_overview.md` - General company information
- `context/business_rules.md` - Business logic and rules
- `context/procedures.md` - Standard operating procedures
- `context/faqs.md` - Frequently asked questions

### 4.3 Writing Good Tool Descriptions

The `description` field in your tools configuration is critical. Write descriptions that:
- Clearly state what the tool does
- Explain when the AI should use it
- Mention the types of questions it can answer
- Include relevant examples if helpful

### 4.4 Schema Files and Database Tables

When configuring data sources:
- Provide clear, comprehensive descriptions for databases
- Use `exclude_columns` to hide sensitive data or irrelevant fields
- Add table-specific descriptions for complex or important tables
- Test your queries to ensure the AI has access to the right data

### 4.5 Prompt Templates

When creating `.prompt` files:
- Use clear, descriptive filenames that match the `name` in `company.yaml`
- Leverage Jinja2 features for dynamic content
- Include comments to explain complex logic
- Test prompts thoroughly with various inputs

---

## 5. Summary

By combining the Python module for logic and the `company.yaml` for configuration, you can create a powerful, 
context-aware, and fully customized AI agent that is deeply integrated with your unique business environment. 
The modular design of IAToolkit ensures that each company operates in complete isolation while sharing the robust
core infrastructure.

The key benefits of this architecture are:
- **Isolation**: Each company has its own data, context, and configuration
- **Customization**: Branding, prompts, and behavior can be tailored per company
- **Scalability**: Add new companies without affecting existing ones
- **Maintainability**: Clear separation between core framework and company-specific code
- **Flexibility**: Mix and match different LLM providers, databases, and storage solutions per company

Start by exploring the `sample_company` implementation, then create your own company following the steps outlined above. 
The configuration file is your primary tool for customization, while the Python module gives you the flexibility to 
implement custom business logic when needed.

IAToolkit’s multi-tenant design works consistently across Community (COMM) and Enterprise (ENT)
editions. The difference between editions is enforced by the LicenseService and does not affect
the structure or configuration of a Company: all Companies follow the same module layout,
YAML configuration model, and integration patterns.
