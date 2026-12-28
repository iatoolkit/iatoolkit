# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

import pytest
from unittest.mock import MagicMock, patch, mock_open
from iatoolkit.common.exceptions import IAToolkitException
import os
from iatoolkit.common.util import Utility
from datetime import datetime, date, time, timedelta
from decimal import Decimal
from uuid import UUID
from cryptography.fernet import Fernet
from flask import Flask

# Generar una clave Fernet de prueba una vez y usarla en el fixture
ACTUAL_FERNET_KEY_FOR_ENV = Fernet.generate_key().decode('utf-8')


class TestUtil:
    @staticmethod
    def create_app():
        app = Flask(__name__)
        app.testing = True
        return app

    def setup_method(self):
        """Crea app y cliente por test."""
        self.app = self.create_app()
        self.client = self.app.test_client()

        self.util = Utility()

        # minimal route to invoke request context and test Utility.get_template_by_language()
        @self.app.route("/template")
        def template_endpoint():
            # call the function under test with template base "index"
            return self.util.get_template_by_language("index")

    @patch("jinja2.Environment.get_template")
    def test_util_when_jinja_error(self, mock_get_template):
        mock_template = MagicMock()
        mock_get_template.return_value = mock_template
        mock_template.render.side_effect = Exception('jinja error')

        with pytest.raises(IAToolkitException) as excinfo:
            self.util.render_prompt_from_template(
                template_pathname='a template',
                query='a query'
            )

        # Validar que la excepción es la esperada
        assert "TEMPLATE_ERROR" == excinfo.value.error_type.name

    @patch("jinja2.Environment.get_template")
    def test_util_when_ok(self, mock_get_template):
        mock_template = MagicMock()
        mock_get_template.return_value = mock_template
        mock_template.render.return_value = 'a large prompt'

        prompt = self.util.render_prompt_from_template(
                template_pathname='a template',
                query='a query'
        )

        # Validar que la excepción es la esperada
        assert "a large prompt" == prompt

    def test_render_prompt_from_string_preserves_explicit_kwargs_over_client_data(self):
        company = MagicMock()
        company.short_name = "acme"

        prompt = self.util.render_prompt_from_string(
            template_string="Empresa={{ company.short_name }} nombre={{ company_name }}",
            client_data={"company": "Acme Consumer", "company_name": "Acme Consumer"},
            company=company,
        )

        assert prompt == "Empresa=acme nombre=Acme Consumer"

    @pytest.mark.parametrize("payload", [
        # Classic Jinja2 SSTI gadgets: walk from a global/literal to the interpreter.
        "{{ cycler.__init__.__globals__['os'].popen('id').read() }}",
        "{{ ''.__class__.__mro__[1].__subclasses__() }}",
        "{{ company.__class__.__init__.__globals__ }}",
        # client_data keys are unpacked into the context, so `rut` is the variable.
        "{{ rut.__class__.__mro__ }}",
    ])
    def test_render_prompt_from_string_is_sandboxed_against_ssti(self, payload):
        """Prompt templates come from tenant users via the GUI/API, so the
        renderer must block the underscore-attribute escape hatches that turn a
        template into remote code execution on the host."""
        with pytest.raises(IAToolkitException) as excinfo:
            self.util.render_prompt_from_string(
                template_string=payload,
                client_data={"rut": "1-9"},
                company=MagicMock(),
            )

        assert excinfo.value.error_type == IAToolkitException.ErrorType.TEMPLATE_ERROR

    def test_render_prompt_from_string_sandbox_keeps_legitimate_features(self):
        """The sandbox must not break what real prompts use: variables, attribute
        access on context objects, loops, conditionals and filters."""
        company = MagicMock()
        company.name = "Acme"

        prompt = self.util.render_prompt_from_string(
            template_string=(
                "{{ company.name | upper }}:"
                "{% for item in items %}{{ item }}{% if not loop.last %},{% endif %}{% endfor %}"
                "|{{ missing | default('n/a') }}|{{ meta.get('k', 'd') }}"
            ),
            client_data={"items": ["a", "b"], "meta": {"k": "v"}},
            company=company,
        )

        assert prompt == "ACME:a,b|n/a|v"

    def test_serialize_datetime(self):
        """Test serialización de datetime"""
        test_datetime = datetime(2024, 1, 1, 12, 0, 0)
        result = self.util.serialize(test_datetime)
        assert result == "2024-01-01T12:00:00"

    def test_serialize_date(self):
        """Test serialización de date"""
        test_date = date(2024, 1, 1)
        result = self.util.serialize(test_date)
        assert result == "2024-01-01"

    def test_serialize_the_other_types_a_sql_column_brings(self):
        """time, interval and uuid columns."""
        assert self.util.serialize(time(9, 30)) == "09:30:00"
        assert self.util.serialize(timedelta(hours=1, minutes=5)) == "1:05:00"
        identifier = UUID("12345678-1234-5678-1234-567812345678")
        assert self.util.serialize(identifier) == str(identifier)

    def test_serialize_decimal(self):
        """Test serialización de Decimal"""
        test_decimal = Decimal('10.5')
        result = self.util.serialize(test_decimal)
        assert result == 10.5
        assert isinstance(result, float)

    def test_serialize_bytes(self):
        """Test serialización de bytes"""
        test_bytes = b"Hello World"
        result = self.util.serialize(test_bytes)
        assert result == "Hello World"
        assert isinstance(result, str)

    def test_serialize_unsupported_type(self):
        """Test serialización de tipo no soportado"""

        class UnsupportedClass:
            pass

        test_obj = UnsupportedClass()
        with pytest.raises(TypeError) as excinfo:
            self.util.serialize(test_obj)

        assert str(excinfo.value).startswith("Type <class")

    def test_load_yaml_from_string_valid(self):
        yaml_content = "key: value\nlist:\n  - item1"
        result = self.util.load_yaml_from_string(yaml_content)
        assert result == {'key': 'value', 'list': ['item1']}

    def test_dump_yaml_to_string_valid(self):
        """Test serialización de dict a string YAML válido."""
        config_dict = {
            'id': 'my_company',
            'parameters': {
                'enabled': True,
                'threshold': 0.5
            },
            'items': ['a', 'b']
        }
        yaml_output = self.util.dump_yaml_to_string(config_dict)

        # Verificar que el output es un string válido y contiene las claves
        assert isinstance(yaml_output, str)
        assert "id: my_company" in yaml_output
        assert "enabled: true" in yaml_output.lower()  # YAML usa lower case para booleanos usualmente
        assert "- a" in yaml_output

        # Verificar round-trip (dump -> load)
        loaded_back = self.util.load_yaml_from_string(yaml_output)
        assert loaded_back == config_dict

    def test_dump_yaml_to_string_handles_unicode(self):
        """Test que los caracteres unicode (tildes, ñ) se preservan."""
        config_dict = {'message': 'acción y ñandú'}
        yaml_output = self.util.dump_yaml_to_string(config_dict)

        assert 'acción y ñandú' in yaml_output
        # Asegurar que no se escapeó como unicode (e.g. \u00f3)
        assert "\\u" not in yaml_output

    def test_dump_yaml_to_string_error(self):
        """Test que se lanza IAToolkitException en caso de error de serialización."""

        # Crear un objeto que yaml no pueda serializar por defecto
        class UnserializableObj:
            pass

        bad_config = {'key': UnserializableObj()}

        with pytest.raises(IAToolkitException) as excinfo:
            self.util.dump_yaml_to_string(bad_config)

        assert excinfo.value.error_type == IAToolkitException.ErrorType.FILE_IO_ERROR
        assert "Failed to generate YAML" in str(excinfo.value)

    def test_load_schema_from_yaml(self):
        mock_yaml_content = """
        field1: "Descripción del campo 1"
        field2: "Descripción del campo 2"
        """
        with patch("builtins.open", mock_open(read_data=mock_yaml_content)) as mock_file:
            schema = self.util.load_schema_from_yaml("fake_path/schema.yaml")

            assert schema == {
                "field1": "Descripción del campo 1",
                "field2": "Descripción del campo 2"
            }

            # test file was open
            mock_file.assert_called_once_with("fake_path/schema.yaml", 'r', encoding='utf-8')


    def test_markdown_context(self):
        md_content = "ejemplo de md context"
        with patch("builtins.open", mock_open(read_data=md_content)) as mock_file:
            context = self.util.load_markdown_context("company_content.md")

            assert context == md_content

            # test file was open
            mock_file.assert_called_once_with("company_content.md", 'r', encoding='utf-8')

    def test_encrypt_decrypt_key_successful(self):
        """Testa encriptación y desencriptación exitosa de una clave."""
        env_vars = {'FERNET_KEY': ACTUAL_FERNET_KEY_FOR_ENV}
        with patch.dict(os.environ, env_vars, clear=True):
            util_with_key = Utility() # Nueva instancia que lee el FERNET_KEY mockeado
            original_key = "mi_api_key_secreta_123_con_ñ_y_tildes_áéíóú"
            encrypted_key = util_with_key.encrypt_key(original_key)

            assert encrypted_key is not None
            assert isinstance(encrypted_key, str)
            assert encrypted_key != original_key

            decrypted_key = util_with_key.decrypt_key(encrypted_key)
            assert decrypted_key == original_key

    def test_encrypt_key_no_fernet_key_env(self):
        """Testa encrypt_key cuando FERNET_KEY no está en el entorno."""
        util_no_env_key = Utility()
        with pytest.raises(IAToolkitException) as excinfo:
            util_no_env_key.encrypt_key("testkey")
        assert excinfo.value.error_type == IAToolkitException.ErrorType.CRYPT_ERROR
        assert "No se pudo obtener variable de ambiente para encriptar" in excinfo.value.message

    def test_encrypt_key_empty_input_key(self):
        """Testa encrypt_key cuando la clave de entrada está vacía, pero FERNET_KEY es válida."""
        env_vars = {'FERNET_KEY': ACTUAL_FERNET_KEY_FOR_ENV}
        with patch.dict(os.environ, env_vars, clear=True):
            util_with_key = Utility() # Nueva instancia con FERNET_KEY
            with pytest.raises(IAToolkitException) as excinfo_empty:
                util_with_key.encrypt_key("")
        assert excinfo_empty.value.error_type == IAToolkitException.ErrorType.CRYPT_ERROR
        assert "falta la clave a encriptar" in excinfo_empty.value.message

    def test_decrypt_key_no_fernet_key_env(self):
        # Primero, encriptar una clave usando un Utility con FERNET_KEY
        # (podríamos usar self.util del setup si supiéramos que no usa FERNET_KEY en __init__,
        # pero es más seguro crear una instancia temporal con la clave para generar el dato de test)
        encrypted_key_valid = ""
        env_vars_for_encryption = {'FERNET_KEY': ACTUAL_FERNET_KEY_FOR_ENV}
        with patch.dict(os.environ, env_vars_for_encryption, clear=True):
            temp_util = Utility()
            encrypted_key_valid = temp_util.encrypt_key("mi_api_key_secreta_123")

        # Ahora, probar la desencriptación sin FERNET_KEY
        util_no_env_key = Utility()
        with pytest.raises(IAToolkitException) as excinfo:
            util_no_env_key.decrypt_key(encrypted_key_valid)
        assert excinfo.value.error_type == IAToolkitException.ErrorType.CRYPT_ERROR
        assert "No se pudo obtener variable de ambiente para desencriptar" in excinfo.value.message

    def test_decrypt_key_empty_input_key(self):
        """Testa decrypt_key cuando la clave encriptada de entrada está vacía o es None, pero FERNET_KEY es válida."""
        env_vars = {'FERNET_KEY': ACTUAL_FERNET_KEY_FOR_ENV}
        with patch.dict(os.environ, env_vars, clear=True):
            util_with_key = Utility() # Nueva instancia con FERNET_KEY
            with pytest.raises(IAToolkitException) as excinfo_empty:
                util_with_key.decrypt_key("")
            assert excinfo_empty.value.error_type == IAToolkitException.ErrorType.CRYPT_ERROR
            assert "falta la clave a encriptar" in excinfo_empty.value.message # Mensaje actual de la implementación

            with pytest.raises(IAToolkitException) as excinfo_none:
                util_with_key.decrypt_key(None)
            assert excinfo_none.value.error_type == IAToolkitException.ErrorType.CRYPT_ERROR
            assert "falta la clave a encriptar" in excinfo_none.value.message # Mensaje actual de la implementación

    def test_encrypt_key_when_exception_in_fermet(self):
        """Testa encrypt_key si FERNET_KEY en el entorno es inválida."""
        invalid_env_fernet_key = "clave_no_valida_para_fernet"
        env_vars = {'FERNET_KEY': invalid_env_fernet_key}
        with patch.dict(os.environ, env_vars, clear=True):
            util_invalid_env_key = Utility()
            with pytest.raises(IAToolkitException) as excinfo:
                util_invalid_env_key.encrypt_key("testkey")
        assert excinfo.value.error_type == IAToolkitException.ErrorType.CRYPT_ERROR
        # El mensaje exacto puede depender de cómo Utility maneje internamente el error de Fernet
        # "No se pudo encriptar la clave" es un buen candidato si hay un try-except genérico.
        # Si Fernet(key) se llama directamente y falla, el mensaje podría ser de Fernet/cryptography.
        # Basado en el código original, la excepción es reenvasada.
        assert "No se pudo encriptar la clave" in excinfo.value.message


    def test_decrypt_key_when_exception_in_fermet(self):
        """Testa decrypt_key si FERNET_KEY en el entorno es inválida."""
        # Encriptar primero con una clave válida
        encrypted_key_valid = ""
        valid_env_vars = {'FERNET_KEY': ACTUAL_FERNET_KEY_FOR_ENV}
        with patch.dict(os.environ, valid_env_vars, clear=True):
            temp_util_for_encrypt = Utility()
            encrypted_key_valid = temp_util_for_encrypt.encrypt_key("some_secret_data")

        # Ahora intentar desencriptar con una FERNET_KEY inválida en el entorno
        invalid_env_fernet_key = "clave_no_valida_para_fernet"
        invalid_env_vars = {'FERNET_KEY': invalid_env_fernet_key, 'PROMPTS_DIR': './prompts'}
        with patch.dict(os.environ, invalid_env_vars, clear=True):
            util_invalid_env_key = Utility()
            with pytest.raises(IAToolkitException) as excinfo:
                util_invalid_env_key.decrypt_key(encrypted_key_valid)
        assert excinfo.value.error_type == IAToolkitException.ErrorType.CRYPT_ERROR
        assert "No se pudo desencriptar la clave" in excinfo.value.message

    def test_validate_rut_when_not_ok(self):
        status = self.util.validate_rut("123456789")
        assert status == False

    def test_validate_rut_not_numeric(self):
        status = self.util.validate_rut("opensoft")
        assert status == False

    def test_validate_rut_when_ok(self):
        assert self.util.validate_rut("31456455-3") == True

    @patch('os.path.exists')
    @patch('os.path.isdir')
    @patch('os.listdir')
    @patch('os.path.isfile')
    def test_get_files_by_extension_success_with_extension(self, mock_isfile, mock_listdir, mock_isdir, mock_exists):
        """Test obtener archivos con extensión, retornando nombres con extensión"""
        # Setup mocks
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.return_value = ['file1.txt', 'file2.txt', 'file3.doc', 'subdir']
        mock_isfile.side_effect = lambda path: not path.endswith('subdir')
        
        result = self.util.get_files_by_extension('/test/directory', '.txt', return_extension=True)
        
        assert result == ['file1.txt', 'file2.txt']
        mock_exists.assert_called_once_with('/test/directory')
        mock_isdir.assert_called_once_with('/test/directory')
        mock_listdir.assert_called_once_with('/test/directory')

    @patch('os.path.exists')
    @patch('os.path.isdir')
    @patch('os.listdir')
    @patch('os.path.isfile')
    def test_get_files_by_extension_success_without_extension(self, mock_isfile, mock_listdir, mock_isdir, mock_exists):
        """Test obtener archivos con extensión, retornando nombres sin extensión"""
        # Setup mocks
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.return_value = ['file1.txt', 'file2.txt', 'file3.doc', 'subdir']
        mock_isfile.side_effect = lambda path: not path.endswith('subdir')
        
        result = self.util.get_files_by_extension('/test/directory', '.txt', return_extension=False)
        
        assert result == ['file1', 'file2']
        mock_exists.assert_called_once_with('/test/directory')
        mock_isdir.assert_called_once_with('/test/directory')
        mock_listdir.assert_called_once_with('/test/directory')

    @patch('os.path.exists')
    @patch('os.path.isdir')
    @patch('os.listdir')
    @patch('os.path.isfile')
    def test_get_files_by_extension_success_extension_without_dot(self, mock_isfile, mock_listdir, mock_isdir, mock_exists):
        """Test obtener archivos con extensión sin punto, retornando nombres sin extensión"""
        # Setup mocks
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.return_value = ['file1.txt', 'file2.txt', 'file3.doc', 'subdir']
        mock_isfile.side_effect = lambda path: not path.endswith('subdir')
        
        result = self.util.get_files_by_extension('/test/directory', 'txt', return_extension=False)
        
        assert result == ['file1', 'file2']
        mock_exists.assert_called_once_with('/test/directory')
        mock_isdir.assert_called_once_with('/test/directory')
        mock_listdir.assert_called_once_with('/test/directory')

    @patch('os.path.exists')
    @patch('os.path.isdir')
    @patch('os.listdir')
    @patch('os.path.isfile')
    def test_get_files_by_extension_empty_result(self, mock_isfile, mock_listdir, mock_isdir, mock_exists):
        """Test cuando no hay archivos con la extensión especificada"""
        # Setup mocks
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.return_value = ['file1.doc', 'file2.pdf', 'subdir']
        mock_isfile.side_effect = lambda path: not path.endswith('subdir')
        
        result = self.util.get_files_by_extension('/test/directory', '.txt')
        
        assert result == []
        mock_exists.assert_called_once_with('/test/directory')
        mock_isdir.assert_called_once_with('/test/directory')
        mock_listdir.assert_called_once_with('/test/directory')

    @patch('os.path.exists')
    @patch('os.path.isdir')
    @patch('os.listdir')
    @patch('os.path.isfile')
    def test_get_files_by_extension_sorted_result(self, mock_isfile, mock_listdir, mock_isdir, mock_exists):
        """Test que los resultados estén ordenados alfabéticamente"""
        # Setup mocks
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.return_value = ['zebra.txt', 'alpha.txt', 'beta.txt', 'subdir']
        mock_isfile.side_effect = lambda path: not path.endswith('subdir')
        
        result = self.util.get_files_by_extension('/test/directory', '.txt', return_extension=True)
        
        assert result == ['alpha.txt', 'beta.txt', 'zebra.txt']
        mock_exists.assert_called_once_with('/test/directory')
        mock_isdir.assert_called_once_with('/test/directory')
        mock_listdir.assert_called_once_with('/test/directory')

    @patch('os.path.exists')
    def test_get_files_by_extension_directory_not_exists(self, mock_exists):
        """Test cuando el directorio no existe"""
        mock_exists.return_value = False
        
        with pytest.raises(IAToolkitException) as excinfo:
            self.util.get_files_by_extension('/nonexistent/directory', '.txt')
        
        assert excinfo.value.error_type == IAToolkitException.ErrorType.FILE_IO_ERROR
        assert "El directorio no existe" in excinfo.value.message
        mock_exists.assert_called_once_with('/nonexistent/directory')

    @patch('os.path.exists')
    @patch('os.path.isdir')
    def test_get_files_by_extension_not_a_directory(self, mock_isdir, mock_exists):
        """Test cuando la ruta existe pero no es un directorio"""
        mock_exists.return_value = True
        mock_isdir.return_value = False
        
        with pytest.raises(IAToolkitException) as excinfo:
            self.util.get_files_by_extension('/path/to/file.txt', '.txt')
        
        assert excinfo.value.error_type == IAToolkitException.ErrorType.FILE_IO_ERROR
        assert "La ruta no es un directorio" in excinfo.value.message
        mock_exists.assert_called_once_with('/path/to/file.txt')
        mock_isdir.assert_called_once_with('/path/to/file.txt')

    @patch('os.path.exists')
    @patch('os.path.isdir')
    @patch('os.listdir')
    def test_get_files_by_extension_os_error(self, mock_listdir, mock_isdir, mock_exists):
        """Test cuando hay un error del sistema operativo al listar el directorio"""
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.side_effect = OSError("Permission denied")
        
        with pytest.raises(IAToolkitException) as excinfo:
            self.util.get_files_by_extension('/test/directory', '.txt')
        
        assert excinfo.value.error_type == IAToolkitException.ErrorType.FILE_IO_ERROR
        assert "Error al buscar archivos en el directorio" in excinfo.value.message
        mock_exists.assert_called_once_with('/test/directory')
        mock_isdir.assert_called_once_with('/test/directory')
        mock_listdir.assert_called_once_with('/test/directory')

    @patch('os.path.exists')
    @patch('os.path.isdir')
    @patch('os.listdir')
    @patch('os.path.isfile')
    def test_get_files_by_extension_with_subdirectories(self, mock_isfile, mock_listdir, mock_isdir, mock_exists):
        """Test que solo se consideren archivos, no subdirectorios"""
        # Setup mocks
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.return_value = ['file1.txt', 'subdir1', 'file2.txt', 'subdir2']
        # Simular que solo los archivos son archivos, los subdirectorios no
        mock_isfile.side_effect = lambda path: 'subdir' not in path
        
        result = self.util.get_files_by_extension('/test/directory', '.txt', return_extension=True)
        
        assert result == ['file1.txt', 'file2.txt']
        mock_exists.assert_called_once_with('/test/directory')
        mock_isdir.assert_called_once_with('/test/directory')
        mock_listdir.assert_called_once_with('/test/directory')

    @patch('os.path.exists')
    @patch('os.path.isdir')
    @patch('os.listdir')
    @patch('os.path.isfile')
    def test_get_files_by_extension_case_sensitive(self, mock_isfile, mock_listdir, mock_isdir, mock_exists):
        """Test que la búsqueda sea sensible a mayúsculas/minúsculas"""
        # Setup mocks
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.return_value = ['file1.txt', 'file2.TXT', 'file3.txt', 'subdir']
        mock_isfile.side_effect = lambda path: not path.endswith('subdir')
        
        result = self.util.get_files_by_extension('/test/directory', '.txt', return_extension=True)
        
        # Solo debe encontrar 'file1.txt' y 'file3.txt', no 'file2.TXT'
        assert result == ['file1.txt', 'file3.txt']
        mock_exists.assert_called_once_with('/test/directory')
        mock_isdir.assert_called_once_with('/test/directory')
        mock_listdir.assert_called_once_with('/test/directory')

    @patch('os.path.exists', return_value=True)
    def test_get_company_template_success(self, mock_exists):
        """
        Prueba que la plantilla de una compañía se cargue correctamente cuando el archivo existe.
        """
        # Arrange
        company_name = "sample_co"
        template_name = "welcome_email.txt"
        template_content = "Hola, bienvenido a {{ company_short_name }}!"
        expected_path = os.path.join(os.getcwd(), f'companies/{company_name}/templates/{template_name}')

        with patch("builtins.open", mock_open(read_data=template_content)) as mock_file:
            # Act
            result = self.util.get_company_template(company_name, template_name)

            # Assert
            mock_exists.assert_called_once_with(expected_path)
            mock_file.assert_called_once_with(expected_path, 'r')
            assert result == template_content

    @patch('os.path.exists', return_value=False)
    def test_get_company_template_file_not_found(self, mock_exists):
        """
        Prueba que la función retorne None si el archivo de la plantilla no existe.
        """
        # Arrange
        company_name = "no_template_co"
        template_name = "non_existent.txt"
        expected_path = os.path.join(os.getcwd(), f'companies/{company_name}/templates/{template_name}')

        with patch("builtins.open") as mock_file:
            # Act
            result = self.util.get_company_template(company_name, template_name)

            # Assert
            mock_exists.assert_called_once_with(expected_path)
            mock_file.assert_not_called()
            assert result is None

    @patch('os.path.exists', return_value=True)
    @patch('logging.exception')
    def test_get_company_template_read_error(self, mock_logging, mock_exists):
        """
        Prueba que la función retorne None y loguee una excepción si hay un error al leer el archivo.
        """
        # Arrange
        company_name = "error_co"
        template_name = "corrupt.txt"
        expected_path = os.path.join(os.getcwd(), f'companies/{company_name}/templates/{template_name}')

        with patch("builtins.open", side_effect=IOError("Permission denied")) as mock_file:
            # Act
            result = self.util.get_company_template(company_name, template_name)

            # Assert
            mock_exists.assert_called_once_with(expected_path)
            mock_file.assert_called_once_with(expected_path, 'r')
            mock_logging.assert_called_once()
            assert result is None

    def test_returns_es_when_lang_es(self):
        """Debe devolver index_es.html cuando lang=es."""
        resp = self.client.get("/template?lang=es")
        assert resp.status_code == 200
        assert resp.data.decode("utf-8") == "index_es.html"

    def test_returns_requested_language_passthrough(self):
        """Debe propagar cualquier valor de lang (p. ej. 'fr')."""
        resp = self.client.get("/template?lang=fr")
        assert resp.status_code == 200
        assert resp.data.decode("utf-8") == "index_fr.html"

    def test_works_with_another_template_base(self):
        """Debe respetar el nombre base de template."""
        @self.app.route("/other")
        def other_endpoint():
            return self.util.get_template_by_language("home")

        resp = self.client.get("/other?lang=es")
        assert resp.status_code == 200
        assert resp.data.decode("utf-8") == "home_es.html"
